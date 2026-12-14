"""Deployment templates are shipped and really copied (1.8.1 packaging fix, #861)."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import click
import pytest
import yaml

from sagaz.cli import _init_handlers as handlers
from sagaz.cli._setup_handlers import _execute_setup

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_ROOT = REPO_ROOT / "sagaz"
RESOURCES = PACKAGE_ROOT / "deployment" / "resources"


class TestTemplatesAreReallyCopied:
    @pytest.mark.parametrize("broker", ["redis", "kafka", "rabbitmq"])
    def test_local_compose_for_each_broker(self, broker, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        handlers._init_local(broker, with_observability=False)

        compose = yaml.safe_load((tmp_path / "docker-compose.yaml").read_text())
        services = " ".join(compose["services"])
        assert broker in services
        assert "postgres" in services

    def test_observability_adds_the_monitoring_folder(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        handlers._init_local("redis", with_observability=True)
        assert (tmp_path / "monitoring").is_dir()
        assert any((tmp_path / "monitoring").rglob("*"))

    def test_missing_template_fails_loudly(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(click.ClickException, match="not available"):
            handlers._copy_resource("local/does-not-exist.yaml", "x.yaml")
        assert not (tmp_path / "x.yaml").exists()

    def test_resources_point_at_the_shipped_directory(self):
        assert Path(str(handlers._resources())) == PACKAGE_ROOT / "deployment" / "resources"


def _compose(directory: Path) -> dict:
    """Load a copied compose file and check what Docker would trip on."""
    compose = yaml.safe_load((directory / "docker-compose.yaml").read_text())
    for name, service in compose["services"].items():
        # A stray line once folded into "grafana/grafana:13.0.0 - GF_...": one token only.
        assert len(service["image"].split()) == 1, f"{name}: image {service['image']!r}"
        for volume in service.get("volumes", []):
            source = str(volume).split(":", 1)[0]
            # A missing file is mounted as an empty directory and breaks the container.
            if source.startswith("./") and Path(source).suffix:
                assert (directory / source).is_file(), f"{name} mounts missing {source}"
    return compose


class TestEveryInitModeCopiesRealFiles:
    """Each `sagaz setup` / `sagaz init --local` mode, against the shipped templates (#861)."""

    @staticmethod
    def _setup(mode: str, **overrides) -> None:
        config = {
            "mode": mode,
            "broker": "redis",
            "oltp_storage": "postgresql",
            "with_ha": False,
            "outbox_storage": "same",
            "separate_outbox": False,
            "with_observability": True,
            "with_benchmarks": False,
            "dev_mode": False,
        }
        config.update(overrides)
        _execute_setup(config)

    @pytest.mark.parametrize("broker", ["redis", "kafka", "rabbitmq"])
    @pytest.mark.parametrize("observability", [True, False])
    def test_local(self, broker, observability, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("local", broker=broker, with_observability=observability)

        services = set(_compose(tmp_path)["services"])
        assert {"postgres", broker} <= services
        assert ({"prometheus", "grafana"} <= services) is observability
        assert (tmp_path / "monitoring" / "prometheus.yml").is_file() is observability

    @pytest.mark.parametrize("observability", [True, False])
    def test_local_ha(self, observability, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("local", with_ha=True, with_observability=observability)

        services = set(_compose(tmp_path)["services"])
        assert {"postgres-primary", "postgres-replica", "pgbouncer-rw", "pgbouncer-ro"} <= services
        assert ("prometheus" in services) is observability
        assert (tmp_path / "init-primary.sh").is_file()
        assert sorted(p.name for p in (tmp_path / "partitioning").iterdir()) == [
            "001_create_partitioned_tables.sql",
            "002_partition_maintenance_functions.sql",
            "003_initial_partitions.sql",
        ]

    @pytest.mark.parametrize("broker", ["redis", "kafka", "rabbitmq"])
    def test_dev_uses_the_preset_broker_service(self, broker, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("local", broker=broker, oltp_storage="in-memory", dev_mode=True)

        services = _compose(tmp_path)["services"]
        assert set(services) == {broker, "prometheus", "grafana"}
        preset = yaml.safe_load((RESOURCES / "local" / broker / "docker-compose.yaml").read_text())
        assert services[broker] == preset["services"][broker]

    def test_dev_without_observability_is_the_broker_only(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("local", broker="kafka", dev_mode=True, with_observability=False)

        assert set(_compose(tmp_path)["services"]) == {"kafka"}
        assert not (tmp_path / "monitoring").exists()

    @pytest.mark.parametrize(("with_ha", "variant"), [(False, "simple"), (True, "ha")])
    def test_k8s(self, with_ha, variant, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("k8s", with_ha=with_ha)

        k8s = tmp_path / "k8s"
        for kustomization in ("base", f"database/{variant}", "monitoring"):
            _assert_kustomization_complete(k8s / kustomization)
        assert (k8s / "jobs" / "migration-job.yaml").is_file()
        other = "ha" if variant == "simple" else "simple"
        assert not (k8s / "database" / other).exists()


def _assert_kustomization_complete(directory: Path) -> None:
    """Every file a copied kustomization names was copied next to it."""
    spec = yaml.safe_load((directory / "kustomization.yaml").read_text())
    names = list(spec.get("resources", []))
    for generator in spec.get("configMapGenerator", []):
        names += [entry.split("=", 1)[-1] for entry in generator.get("files", [])]
    assert names, directory
    for name in names:
        assert (directory / name).is_file(), f"{directory}: {name} was not copied"


def test_every_package_data_pattern_matches_files():
    """Guards the 1.8.0 regression: package-data pointed at a moved directory."""
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    patterns = config["tool"]["setuptools"]["package-data"]["sagaz"]

    for pattern in patterns:
        matches = [p for p in PACKAGE_ROOT.glob(pattern) if p.is_file()]
        assert matches, f"package-data pattern {pattern!r} matches no files"

    shipped = {p for pattern in patterns for p in PACKAGE_ROOT.glob(pattern) if p.is_file()}
    templates = {p for p in (PACKAGE_ROOT / "deployment" / "resources").rglob("*") if p.is_file()}
    assert templates <= shipped


def _docker_compose_cli() -> bool:
    """``docker compose config`` needs the CLI plugin only, not a running daemon."""
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False, timeout=60
    )
    return probe.returncode == 0


@pytest.mark.skipif(not _docker_compose_cli(), reason="docker compose CLI not installed")
@pytest.mark.parametrize(
    "compose",
    sorted(
        p.relative_to(RESOURCES).as_posix() for p in RESOURCES.glob("local/*/docker-compose.yaml")
    ),
)
def test_docker_compose_accepts_the_preset(compose):
    result = subprocess.run(
        ["docker", "compose", "-f", str(RESOURCES / compose), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
