"""The topology and formation pages name real paths and every local template (#863)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
INFRASTRUCTURE = REPO_ROOT / "docs" / "infrastructure"
PAGE = INFRASTRUCTURE / "topologies.md"
PAGES = (PAGE, INFRASTRUCTURE / "formations.md")
RESOURCES = REPO_ROOT / "sagaz" / "deployment" / "resources"

# Paths from the repository root, and template paths relative to the resources tree.
REPO_PREFIXES = ("sagaz/", "tests/", "scripts/", "docs/", ".github/")
RESOURCE_PREFIXES = ("local/", "k8s/", "charts/")
CODE = re.compile(r"`([^`\s]+)`")


def _named_paths(page: Path = PAGE) -> list[str]:
    text = page.read_text(encoding="utf-8")
    return sorted(
        {p for p in CODE.findall(text) if p.startswith(REPO_PREFIXES + RESOURCE_PREFIXES)}
    )


def _resolve(path: str) -> Path:
    """The file a named path designates: a pytest node id names its module."""
    path = path.split("::", 1)[0]
    root = RESOURCES if path.startswith(RESOURCE_PREFIXES) else REPO_ROOT
    return root / path


def test_the_page_names_paths():
    paths = _named_paths()
    # Sanity: the scan sees templates, tests, scripts and demonstrations.
    assert "local/outbox/" in paths
    assert "scripts/template_e2e/presets.py" in paths
    assert any(p.startswith("tests/integration/") for p in paths)
    assert any(p.startswith("sagaz/demonstrations/") for p in paths)


@pytest.mark.parametrize(
    ("page", "path"), [(page.name, path) for page in PAGES for path in _named_paths(page)]
)
def test_named_path_exists(page, path):
    assert _resolve(path).exists(), f"{page} names {path}, which does not exist"


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
@pytest.mark.parametrize(
    "template", sorted(p.parent.name for p in RESOURCES.glob("local/*/docker-compose.yaml"))
)
def test_every_local_template_is_on_the_page(page, template):
    assert f"`local/{template}/`" in page.read_text(encoding="utf-8"), (
        f"local/{template}/ ships without a row in {page.relative_to(REPO_ROOT)}"
    )


def test_the_formations_page_is_in_the_nav_and_linked():
    assert "infrastructure/formations.md" in (REPO_ROOT / "mkdocs.yml").read_text()
    for doc in ("docs/infrastructure/topologies.md", "docs/reference/execution-guarantees.md"):
        assert "formations.md" in (REPO_ROOT / doc).read_text(encoding="utf-8"), doc


def test_the_page_is_in_the_nav_and_linked():
    assert "infrastructure/topologies.md" in (REPO_ROOT / "mkdocs.yml").read_text()
    for doc in (
        "docs/reference/execution-guarantees.md",
        "docs/infrastructure/deployment/kubernetes.md",
        "docs/library/quickstart.md",
        "sagaz/deployment/resources/README.md",
    ):
        assert "topologies.md" in (REPO_ROOT / doc).read_text(encoding="utf-8"), doc
