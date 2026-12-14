"""The Kustomize directories under ``sagaz/deployment`` load (#836).

The monitoring ``kustomization.yaml`` listed ``prometheus-alerts.yaml`` and
``grafana-dashboard-*.json``, which were not there, so ``kubectl apply -k`` failed. The
reference tests need only PyYAML; the build tests run ``kustomize build`` (or
``kubectl kustomize``) and are skipped when neither is on PATH.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOYMENT = ROOT / "sagaz" / "deployment"
K8S = DEPLOYMENT / "resources" / "k8s"
KUSTOMIZATIONS = sorted(DEPLOYMENT.rglob("kustomization.yaml"))
KUSTOMIZE = shutil.which("kustomize")
KUBECTL = shutil.which("kubectl")

needs_kustomize = pytest.mark.skipif(
    KUSTOMIZE is None and KUBECTL is None, reason="neither kustomize nor kubectl is installed"
)


def _ids(path: Path) -> str:
    return str(path.parent.relative_to(DEPLOYMENT))


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _is_remote(ref: str) -> bool:
    return "://" in ref or ref.startswith(("github.com/", "git@"))


def _generator_file(entry: str) -> str:
    """The path of a generator ``files`` entry, which may be ``key=path``."""
    return entry.split("=", 1)[1] if "=" in entry else entry


def referenced(kustomization: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Every local path a kustomization names, with the field that names it."""
    for field in ("resources", "bases", "components", "crds"):
        for ref in kustomization.get(field) or []:
            if not _is_remote(ref):
                yield field, ref
    for field in ("configMapGenerator", "secretGenerator"):
        for generator in kustomization.get(field) or []:
            for entry in generator.get("files") or []:
                yield f"{field}.files", _generator_file(entry)
            for entry in generator.get("envs") or []:
                yield f"{field}.envs", entry
            if generator.get("env"):
                yield f"{field}.env", generator["env"]
    for field in ("patches", "patchesJson6902"):
        for patch in kustomization.get(field) or []:
            if patch.get("path"):
                yield field, patch["path"]
    for patch in kustomization.get("patchesStrategicMerge") or []:
        # An entry is a path, or an inline patch (which spans lines).
        if "\n" not in patch:
            yield "patchesStrategicMerge", patch


def test_the_kustomizations_are_found():
    assert {_ids(path) for path in KUSTOMIZATIONS} == {
        "resources/k8s/base",
        "resources/k8s/database/ha",
        "resources/k8s/database/simple",
        "resources/k8s/monitoring",
    }


def test_referenced_reads_every_field():
    kustomization = {
        "resources": ["a.yaml", "https://example.com/remote.yaml"],
        "configMapGenerator": [{"files": ["b.json", "key.yml=c.yml"], "envs": ["d.env"]}],
        "secretGenerator": [{"env": "e.env"}],
        "patches": [{"path": "f.yaml"}, {"patch": "inline"}],
        "patchesStrategicMerge": ["g.yaml", "kind: X\nmetadata: {}\n"],
    }
    assert [ref for _, ref in referenced(kustomization)] == [
        "a.yaml",
        "b.json",
        "c.yml",
        "d.env",
        "e.env",
        "f.yaml",
        "g.yaml",
    ]


@pytest.mark.parametrize("path", KUSTOMIZATIONS, ids=_ids)
def test_every_referenced_path_exists(path: Path):
    missing = [
        f"{field}: {ref}"
        for field, ref in referenced(_load(path))
        if not (path.parent / ref).exists()
    ]
    assert missing == []


@pytest.mark.parametrize("path", KUSTOMIZATIONS, ids=_ids)
def test_generated_files_stay_in_the_kustomization(path: Path):
    """Kustomize refuses to read a generator or patch file outside its root by default."""
    root = path.parent.resolve()
    outside = [
        f"{field}: {ref}"
        for field, ref in referenced(_load(path))
        if field not in {"resources", "bases", "components"}
        and not (root / ref).resolve().is_relative_to(root)
    ]
    assert outside == []


def test_a_resource_directory_is_a_kustomization():
    for path in KUSTOMIZATIONS:
        for field, ref in referenced(_load(path)):
            target = path.parent / ref
            if field in {"resources", "bases", "components"} and target.is_dir():
                assert (target / "kustomization.yaml").exists(), f"{_ids(path)}: {ref}"


def test_the_monitoring_kustomization_ships_the_rules_and_dashboards():
    """The rules and dashboards the monitoring directory holds are all deployed."""
    monitoring = K8S / "monitoring"
    refs = {ref for _, ref in referenced(_load(monitoring / "kustomization.yaml"))}
    rules = {
        str(path.relative_to(monitoring))
        for path in monitoring.rglob("*")
        if path.suffix in {".yml", ".yaml"} and "- alert:" in path.read_text(encoding="utf-8")
    }
    dashboards = {str(path.relative_to(monitoring)) for path in monitoring.rglob("*.json")}
    assert rules == {"alertmanager-rules.yml", "alerts/postgres-alerts.yaml"}
    assert rules | dashboards <= refs


def test_the_ha_partitioning_scripts_match_the_local_ones():
    """``database/ha/partitioning`` is a copy of the Docker Compose migrations.

    Kustomize reads generator files only inside the kustomization root, so the HA
    ConfigMap needs its own copy.
    """
    local = DEPLOYMENT / "resources" / "local" / "postgres" / "partitioning"
    ha = K8S / "database" / "ha" / "partitioning"
    names = sorted(path.name for path in local.glob("*.sql"))
    assert names == sorted(path.name for path in ha.glob("*.sql"))
    for name in names:
        assert (ha / name).read_bytes() == (local / name).read_bytes(), name


def _build(directory: Path) -> subprocess.CompletedProcess[str]:
    cmd = [KUSTOMIZE, "build"] if KUSTOMIZE else [str(KUBECTL), "kustomize"]
    return subprocess.run(
        [*map(str, cmd), str(directory)], capture_output=True, text=True, check=False, timeout=120
    )


@needs_kustomize
@pytest.mark.parametrize("path", KUSTOMIZATIONS, ids=_ids)
def test_kustomize_builds(path: Path):
    result = _build(path.parent)
    assert result.returncode == 0, result.stderr
    assert [doc for doc in yaml.safe_load_all(result.stdout) if doc]


@needs_kustomize
def test_the_monitoring_build_holds_the_alert_rules():
    result = _build(K8S / "monitoring")
    assert result.returncode == 0, result.stderr
    configmaps = {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc["kind"] == "ConfigMap"
    }
    assert (
        "- alert: SagaHighFailureRate"
        in configmaps["sagaz-alert-rules"]["data"]["sagaz-alerts.yml"]
    )
    assert "saga-alerts.yaml" in configmaps["prometheus-alerts"]["data"]
    dashboards = next(name for name in configmaps if name.startswith("sagaz-grafana-dashboards"))
    assert set(configmaps[dashboards]["data"]) == {
        "grafana-dashboard-main.json",
        "grafana-dashboard-outbox.json",
        "grafana-dashboard-logs.json",
    }
