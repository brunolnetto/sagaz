"""Deployment templates are shipped and really copied (1.8.1 packaging fix, #861)."""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import click
import pytest
import yaml

from sagaz.cli import _init_handlers as handlers
from sagaz.cli._deploy_local import COPIED_DASHBOARDS as COPIED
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


def _compose(directory: Path, *, directories: bool = False) -> dict:
    """Load a copied compose file and check what Docker would trip on.

    With ``directories``, mounted directories must exist too.
    """
    compose = yaml.safe_load((directory / "docker-compose.yaml").read_text())
    for name, service in compose["services"].items():
        # A stray line once folded into "grafana/grafana:13.0.0 - GF_...": one token only.
        assert len(service["image"].split()) == 1, f"{name}: image {service['image']!r}"
        for volume in service.get("volumes", []):
            source = str(volume).split(":", 1)[0]
            # A missing file is mounted as an empty directory and breaks the container.
            if source.startswith(("./", "../")) and Path(source).suffix:
                assert (directory / source).is_file(), f"{name} mounts missing {source}"
            elif directories and source.startswith(("./", "../")):
                assert (directory / source).exists(), f"{name} mounts missing {source}"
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
        # Grafana gets the datasource and the dashboards shipped for Kubernetes (#882).
        dashboards = tmp_path / "monitoring" / "grafana" / "dashboards"
        shipped = sorted(p.name for p in (RESOURCES / "k8s/monitoring/dashboards").iterdir())
        assert sorted(p.name for p in dashboards.glob("*")) == (shipped if observability else [])
        provisioning = tmp_path / "monitoring" / "grafana" / "provisioning"
        assert (provisioning / "datasources" / "prometheus.yaml").is_file() is observability
        if observability:
            grafana = _compose(tmp_path)["services"]["grafana"]
            assert f"./{COPIED}:/var/lib/grafana/dashboards:ro" in grafana["volumes"]

    @pytest.mark.parametrize("observability", [True, False])
    def test_local_ha(self, observability, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._setup("local", with_ha=True, with_observability=observability)

        services = set(_compose(tmp_path, directories=True)["services"])
        assert {"postgres-primary", "postgres-replica", "pgbouncer-rw", "pgbouncer-ro"} <= services
        assert ("prometheus" in services) is observability
        # Grafana gets a datasource and the dashboards shipped for Kubernetes (#877).
        dashboards = tmp_path / "monitoring" / "grafana" / "dashboards"
        shipped = sorted(p.name for p in (RESOURCES / "k8s/monitoring/dashboards").iterdir())
        assert sorted(p.name for p in dashboards.glob("*")) == (shipped if observability else [])
        provisioning = tmp_path / "monitoring" / "grafana" / "provisioning"
        assert (provisioning / "datasources" / "prometheus.yaml").is_file() is observability
        assert (tmp_path / "init-primary.sh").is_file()
        # The template creates no sagaz table (#939): no partitioning SQL.
        assert (tmp_path / "init-extensions.sql").is_file()
        assert not (tmp_path / "partitioning").exists()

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


# The topology templates (#864): each runs as shipped, and a CI job runs a saga
# through it (.github/workflows/deployment-templates.yml, #866).
TOPOLOGIES = {
    "outbox": {"postgres", "redis", "outbox-worker"},
    "cdc": {"postgres", "kafka", "connect", "register-connector", "outbox-worker"},
    "choreography": {"redis", "orders", "inventory", "payments", "tracker"},
    "multi_region": {"redis", "worker-eu-west-1", "worker-ap-south-1"},
    "observability": {"prometheus", "alertmanager", "loki", "promtail", "jaeger", "grafana"},
}


@pytest.mark.parametrize("topology", sorted(TOPOLOGIES))
class TestTopologyTemplates:
    def test_runs_the_sufficient_services(self, topology):
        directory = RESOURCES / "local" / topology
        assert set(_compose(directory, directories=True)["services"]) == TOPOLOGIES[topology]

    def test_builds_sagaz_from_a_dockerfile_in_the_template(self, topology):
        directory = RESOURCES / "local" / topology
        for name, service in _compose(directory)["services"].items():
            if "build" not in service:
                continue
            assert service["build"]["context"] == ".", name
            assert (directory / "Dockerfile").is_file()
            # CI builds this commit instead of the PyPI release.
            assert service["build"]["args"]["SAGAZ_SOURCE"] == "${SAGAZ_SOURCE:-}", name
            extras = service["build"]["args"]["SAGAZ_EXTRAS"]
            assert f"ARG SAGAZ_EXTRAS={extras}" in (directory / "Dockerfile").read_text()

    def test_readme_names_services_run_and_check(self, topology):
        readme = (RESOURCES / "local" / topology / "README.md").read_text(encoding="utf-8")
        for section in ("## Services", "**Optional:**", "## Run it", "## End-to-end check"):
            assert section in readme, f"{topology}/README.md lacks {section}"
        for service in TOPOLOGIES[topology]:
            assert f"`{service}`" in readme, f"{topology}/README.md does not list {service}"
        assert f"scripts/template_e2e/{topology}.py" in readme

    def test_has_an_end_to_end_check(self, topology):
        assert (REPO_ROOT / "scripts" / "template_e2e" / f"{topology}.py").is_file()


def test_observability_mounts_the_shipped_rules_and_dashboards():
    """The alert rules and dashboards are the k8s/monitoring ones, not copies."""
    services = _compose(RESOURCES / "local" / "observability")["services"]
    mounts = [v.split(":", 1)[0] for s in services.values() for v in s.get("volumes", [])]
    assert "../../k8s/monitoring/alertmanager-rules.yml" in mounts
    assert "../../k8s/monitoring/dashboards" in mounts
    assert not list((RESOURCES / "local" / "observability").rglob("*.json"))


def test_cdc_registers_the_shipped_connector():
    services = _compose(RESOURCES / "local" / "cdc")["services"]
    assert "wal_level=logical" in services["postgres"]["command"]
    mounts = [v.split(":", 1)[0] for v in services["register-connector"]["volumes"]]
    assert "../postgres/debezium/saga-outbox-connector.json" in mounts
    assert services["outbox-worker"]["environment"]["SAGAZ_OUTBOX_MODE"] == "cdc"


# The older presets (#877).
def test_ha_preset_mounts_shipped_grafana_files():
    """Grafana once mounted provisioning and dashboard directories that were not shipped."""
    services = _compose(RESOURCES / "local" / "postgres", directories=True)["services"]
    mounts = [v.split(":", 1)[0] for v in services["grafana"]["volumes"]]
    assert "../../k8s/monitoring/dashboards" in mounts
    provisioning = RESOURCES / "local/postgres/monitoring/grafana/provisioning"
    assert (provisioning / "datasources" / "prometheus.yaml").is_file()
    assert (provisioning / "dashboards" / "dashboards.yaml").is_file()


@pytest.mark.parametrize(
    "preset",
    # The lakehouse mounts jars that its fetch-jars.sh downloads.
    sorted(
        p.parent.name
        for p in RESOURCES.glob("local/*/docker-compose.yaml")
        if p.parent.name != "lakehouse"
    ),
)
def test_preset_mounts_resolve(preset):
    _compose(RESOURCES / "local" / preset, directories=True)


def _postgres_data_mounts(compose: dict) -> list[tuple[str, int, str]]:
    """(service, major, target) of each named volume on a ``postgres:<major>`` image."""
    found = []
    for name, service in compose["services"].items():
        match = re.fullmatch(r"postgres:(\d+)(?:[.-].*)?", service.get("image", ""))
        if not match:
            continue
        for volume in service.get("volumes", []):
            source, _, target = str(volume).partition(":")
            if not source.startswith(("./", "../", "/")):
                found.append((name, int(match.group(1)), target.split(":")[0]))
    return found


def _generated_composes(tmp_path: Path) -> list[Path]:
    from sagaz.cli._deploy_hybrid import _init_hybrid

    _init_hybrid("kafka")
    return [tmp_path / "hybrid" / "docker-compose.yaml"]


def test_postgres_18_keeps_its_data_under_var_lib_postgresql(tmp_path, monkeypatch):
    """Since PostgreSQL 18 the image stores data in /var/lib/postgresql/<major>/docker."""
    monkeypatch.chdir(tmp_path)
    composes = [*RESOURCES.glob("local/*/docker-compose.yaml"), *_generated_composes(tmp_path)]
    mounts = [
        m for path in composes for m in _postgres_data_mounts(yaml.safe_load(path.read_text()))
    ]
    assert len(mounts) >= 6, mounts
    for service, major, target in mounts:
        expected = "/var/lib/postgresql" if major >= 18 else "/var/lib/postgresql/data"
        assert target == expected, f"{service} on postgres:{major} mounts {target}"
