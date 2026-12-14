"""Every deployment template path named in the CLI and the docs exists (#861).

The CLI copies files out of ``sagaz/deployment/resources``; the docs tell users to
``kubectl apply`` or ``docker compose`` them. Both drifted from the tree once, so
each named path is checked against it here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CLI_DIR = REPO_ROOT / "sagaz" / "cli"
RESOURCES = REPO_ROOT / "sagaz" / "deployment" / "resources"

COPY_FUNCTIONS = {"_copy_resource", "_copy_dir_resource", "_load_compose"}

# What each placeholder of an f-string path can be.
PLACEHOLDERS = {
    "broker": ("redis", "rabbitmq", "kafka"),
    "_broker_or_default(broker)": ("redis", "rabbitmq", "kafka"),
    "variant": ("simple", "ha"),
    "HA_DIR": ("local/postgres",),
}

# Docs that record history or proposals, not instructions for the current tree.
HISTORICAL_DOCS = (
    "docs/archive/",
    "docs/architecture/adr/",
    "docs/architecture/implementation-plans/",
    "docs/architecture/cdc/",
    "docs/development/changelog.md",
)

# A resources path: optionally prefixed with the package directory, not part of a
# longer path or URL (``/usr/local/bin``, ``https://.../k8s/...``).
DOC_PATH = re.compile(
    r"(?<![\w./-])(?P<prefix>sagaz/(?:deployment/)?resources/)?"
    r"(?P<path>(?:k8s|local)/[\w.*/-]*[\w*/])"
)


def _expand(node: ast.expr) -> list[str] | None:
    """Every value a path argument can take, or ``None`` when it is not a template path."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if not isinstance(node, ast.JoinedStr):
        return None

    values = [""]
    for part in node.values:
        if isinstance(part, ast.Constant):
            values = [v + str(part.value) for v in values]
            continue
        assert isinstance(part, ast.FormattedValue)
        options = PLACEHOLDERS.get(ast.unparse(part.value))
        if options is None:
            return None  # e.g. the recursion inside _copy_dir_resource
        values = [v + option for v in values for option in options]
    return values


def _cli_resource_paths() -> list[tuple[str, str]]:
    found = []
    for module in sorted(CLI_DIR.glob("_deploy_*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id not in COPY_FUNCTIONS or not node.args:
                continue
            for path in _expand(node.args[0]) or []:
                found.append((module.name, path))
    return found


def _doc_files() -> list[Path]:
    docs = [
        p
        for p in (REPO_ROOT / "docs").rglob("*.md")
        if not p.relative_to(REPO_ROOT).as_posix().startswith(HISTORICAL_DOCS)
    ]
    # The READMEs of the local templates name the files they mount (#864).
    return [*sorted(docs), RESOURCES / "README.md", *sorted(RESOURCES.glob("local/*/README.md"))]


def _exists(path: str) -> bool:
    if "*" in path:
        return any(RESOURCES.glob(path))
    return (RESOURCES / path).exists()


def test_cli_names_template_paths():
    paths = {path for _, path in _cli_resource_paths()}
    # Sanity: the scan sees the local presets and the k8s manifests.
    assert "local/postgres/docker-compose.yaml" in paths
    assert "k8s/base" in paths
    assert "k8s/database/ha" in paths


@pytest.mark.parametrize(("module", "path"), _cli_resource_paths())
def test_cli_resource_path_exists(module, path):
    assert _exists(path), f"{module} copies {path!r}, absent from {RESOURCES}"


def test_docs_resource_paths_exist():
    missing = []
    for doc in _doc_files():
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for match in DOC_PATH.finditer(line):
                where = f"{doc.relative_to(REPO_ROOT)}:{number}: {match.group(0)}"
                prefix = match.group("prefix")
                if prefix and prefix != "sagaz/deployment/resources/":
                    missing.append(f"{where} (templates live in sagaz/deployment/resources/)")
                elif not _exists(match.group("path")):
                    missing.append(where)
    assert not missing, "paths absent from the resources tree:\n" + "\n".join(missing)


def test_doc_path_pattern_skips_unrelated_paths():
    text = "/usr/local/bin/kind https://x/sagaz/deployment/resources/k8s/README.md"
    assert not DOC_PATH.findall(text)
    match = DOC_PATH.search("apply -f k8s/jobs/migration-job.yaml.")
    assert match is not None
    assert match.group("path") == "k8s/jobs/migration-job.yaml"
