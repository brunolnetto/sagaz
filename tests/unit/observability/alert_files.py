"""The alert rule files sagaz ships, found and parsed for the alert tests (#617, #737).

A rules file is found by content, not listed by hand: every YAML file under
``sagaz/deployment`` or ``docs`` that defines an alert is checked, so a new one cannot
be left out.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
SEARCHED = (ROOT / "sagaz" / "deployment", ROOT / "docs")
K8S_MONITORING = ROOT / "sagaz" / "deployment" / "resources" / "k8s" / "monitoring"
K8S_RULES = K8S_MONITORING / "alertmanager-rules.yml"
DOCS_RULES = ROOT / "docs" / "monitoring" / "alertmanager-rules.yml"


def rule_files() -> list[Path]:
    """Every YAML file under ``sagaz/deployment`` and ``docs`` that defines an alert."""
    return [
        path
        for base in SEARCHED
        for path in sorted(base.rglob("*"))
        if path.suffix in {".yml", ".yaml"} and "- alert:" in path.read_text(encoding="utf-8")
    ]


def rule_documents(path: Path) -> Iterator[Any]:
    """The Prometheus rule files in ``path``: the file itself, or each a ConfigMap embeds."""
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if isinstance(document, dict) and document.get("kind") == "ConfigMap":
            for embedded in (document.get("data") or {}).values():
                yield yaml.safe_load(embedded)
        elif document is not None:
            yield document


def alerts(path: Path) -> Iterator[dict[str, Any]]:
    """The alerting rules of every rule group in ``path``."""
    for document in rule_documents(path):
        for group in document.get("groups") or []:
            for rule in group.get("rules") or []:
                if "alert" in rule:
                    yield rule
