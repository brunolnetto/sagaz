"""Every PostgreSQL container keeps its data where its image writes it (#953).

Since PostgreSQL 18 the official image keeps its data in ``/var/lib/postgresql/<major>/docker``
and declares ``/var/lib/postgresql`` as its volume, so a volume at ``/var/lib/postgresql/data``
holds nothing and an existing volume from an older major version is not detected. Before 18
the image writes to ``/var/lib/postgresql/data``. This scans every Compose file and Kubernetes
manifest in the repository (Helm templates excepted: they are not YAML until rendered) and checks
each ``postgres:<major>`` container's data mount against its major version.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "site", ".claude", "templates", "build"}
POSTGRES_IMAGE = re.compile(r"(?:docker\.io/)?(?:library/)?postgres:(\d+)(?:[.-].*)?")
NEW_PATH = "/var/lib/postgresql"
OLD_PATH = "/var/lib/postgresql/data"


def _yaml_files() -> list[Path]:
    return sorted(
        path
        for pattern in ("*.yaml", "*.yml")
        for path in ROOT.rglob(pattern)
        if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts[:-1])
    )


def _documents(path: Path) -> list[Any]:
    try:
        return list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except yaml.YAMLError:
        return []


def _containers(node: Any) -> Iterator[dict[str, Any]]:
    """Every mapping with an ``image`` key: Compose services and Kubernetes containers."""
    if isinstance(node, dict):
        if isinstance(node.get("image"), str):
            yield node
        for value in node.values():
            yield from _containers(value)
    elif isinstance(node, list):
        for value in node:
            yield from _containers(value)


def _targets(container: dict[str, Any]) -> list[str]:
    """The container paths of its Compose ``volumes`` and Kubernetes ``volumeMounts``."""
    targets: list[str] = []
    for volume in container.get("volumes") or []:
        if isinstance(volume, dict):
            targets.append(str(volume.get("target", "")))
        else:
            targets.append(str(volume).split(":")[1] if ":" in str(volume) else str(volume))
    for mount in container.get("volumeMounts") or []:
        if isinstance(mount, dict):
            targets.append(str(mount.get("mountPath", "")))
    return [target.rstrip("/") for target in targets]


def postgres_mounts(document: Any) -> list[tuple[str, int, str]]:
    """(image, major, target) for each mount of a ``postgres:<major>`` container."""
    found: list[tuple[str, int, str]] = []
    for container in _containers(document):
        match = POSTGRES_IMAGE.fullmatch(container["image"])
        if match:
            major = int(match.group(1))
            found.extend((container["image"], major, t) for t in _targets(container))
    return found


def misplaced(major: int, target: str) -> bool:
    """A data mount the image of this major version does not write to."""
    return target == OLD_PATH if major >= 18 else target == NEW_PATH


MOUNTS = [
    (path.relative_to(ROOT).as_posix(), image, major, target)
    for path in _yaml_files()
    for document in _documents(path)
    for image, major, target in postgres_mounts(document)
]


def test_the_scan_sees_compose_files_and_k8s_manifests() -> None:
    files = {mount[0] for mount in MOUNTS}
    assert "docker-compose.yaml" in files
    assert "sagaz/deployment/resources/k8s/database/simple/postgresql.yaml" in files
    assert any(major >= 18 for _, _, major, _ in MOUNTS)
    assert any(major < 18 for _, _, major, _ in MOUNTS)


@pytest.mark.parametrize(("path", "image", "major", "target"), MOUNTS)
def test_postgres_data_mount_matches_the_image_layout(
    path: str, image: str, major: int, target: str
) -> None:
    expected = NEW_PATH if major >= 18 else OLD_PATH
    assert not misplaced(major, target), (
        f"{path}: {image} mounts {target}; postgres {major} keeps its data under {expected}"
    )


@pytest.mark.parametrize(
    ("document", "bad"),
    [
        ({"services": {"db": {"image": "postgres:19-alpine", "volumes": ["d:/var/lib/postgresql/data"]}}}, True),
        ({"services": {"db": {"image": "postgres:19", "volumes": ["d:/var/lib/postgresql"]}}}, False),
        ({"services": {"db": {"image": "postgres:16", "volumes": [{"type": "volume", "source": "d", "target": "/var/lib/postgresql"}]}}}, True),
        ({"spec": {"containers": [{"image": "postgres:18", "volumeMounts": [{"mountPath": "/var/lib/postgresql/data"}]}]}}, True),
        ({"spec": {"containers": [{"image": "postgres:16-alpine", "volumeMounts": [{"mountPath": "/var/lib/postgresql/data"}]}]}}, False),
    ],
)  # fmt: skip
def test_the_check_tells_old_and_new_layouts_apart(document: dict[str, Any], bad: bool) -> None:
    assert any(misplaced(major, target) for _, major, target in postgres_mounts(document)) is bad
