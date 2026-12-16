"""The shipped alert rules load in Prometheus, agree with each other and link a runbook.

#737 reconciled them: two different rules were named ``OutboxHighLag``, the docs copy of
the rules had drifted from the shipped one, the Kubernetes rules file carried AlertManager
``inhibit_rules`` (which Prometheus refuses in a rules file), and runbook links pointed
at placeholder sites. These tests keep it that way. That every queried metric is emitted
is ``test_alert_metrics.py``'s job.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from tests.unit.observability.alert_files import (
    DOCS_RULES,
    K8S_RULES,
    ROOT,
    alerts,
    rule_documents,
    rule_files,
)

RULE_FILES = rule_files()
ALERTING_GUIDE = ROOT / "docs" / "operations" / "alerting.md"
#: The #733 contract's alerts, with their expressions, are kept with the epic's history.
SIGNALS_HISTORY = ROOT / "project" / "engineering" / "observability-signals-history.md"
RUNBOOKS = "https://sagaz.readthedocs.io/en/latest/operations/alerting/#"

#: The keys Prometheus accepts (it refuses a rules file with any other).
GROUP_KEYS = {"name", "interval", "limit", "query_offset", "labels", "rules"}
RULE_KEYS = {"alert", "record", "expr", "for", "keep_firing_for", "labels", "annotations"}


def _ids(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _flat(expr: str) -> str:
    """The expression without whitespace, which PromQL ignores."""
    return "".join(expr.split())


def test_every_rules_file_is_found():
    assert {_ids(path) for path in RULE_FILES} == {
        "sagaz/deployment/resources/k8s/monitoring/alertmanager-rules.yml",
        "sagaz/deployment/resources/k8s/monitoring/alerts/postgres-alerts.yaml",
        "docs/operations/alertmanager-rules.yml",
    }


@pytest.mark.parametrize("path", RULE_FILES, ids=_ids)
def test_rules_files_hold_only_what_prometheus_accepts(path: Path):
    for document in rule_documents(path):
        assert set(document) == {"groups"}
        for group in document["groups"]:
            assert set(group) <= GROUP_KEYS, group["name"]
            for rule in group["rules"]:
                assert set(rule) <= RULE_KEYS, rule.get("alert")


@pytest.mark.parametrize("path", RULE_FILES, ids=_ids)
def test_every_alert_has_a_severity_and_the_annotations(path: Path):
    for rule in alerts(path):
        assert rule["expr"].strip(), rule["alert"]
        assert rule["labels"]["severity"] in {"warning", "critical"}, rule["alert"]
        assert {"summary", "description", "runbook_url"} <= set(rule["annotations"])


def test_the_docs_copy_has_the_shipped_rules():
    """``docs/operations/alertmanager-rules.yml`` is a copy of the Kubernetes rule groups."""
    assert list(rule_documents(DOCS_RULES)) == list(rule_documents(K8S_RULES))


def _meaning(rule: dict[str, Any]) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """What a rule fires on and how: its expression, duration and labels (severity)."""
    labels = tuple(sorted((rule.get("labels") or {}).items()))
    return _flat(rule["expr"]), rule.get("for", "0m"), labels


def test_an_alert_name_means_one_thing():
    """Rules may share a name only with the same expression, duration and labels.

    #737: two ``OutboxHighLag`` with different expressions. #836: ``SagaHighFailureRate``
    as a warning in one file and critical in the other.
    """
    meanings: dict[str, set[tuple[Any, ...]]] = defaultdict(set)
    for path in RULE_FILES:
        for rule in alerts(path):
            meanings[rule["alert"]].add(_meaning(rule))
    assert {name: found for name, found in meanings.items() if len(found) > 1} == {}
    assert {expr for expr, _, _ in meanings["OutboxHighLag"]} == {
        "max(sagaz_outbox_lag_seconds)>60"
    }


def test_an_alert_is_shipped_once():
    """Each alert is defined once, in one file sagaz ships (#836).

    Deploying every rules file must not fire one alert twice. The docs copy of
    ``alertmanager-rules.yml`` is not shipped; ``test_the_docs_copy_has_the_shipped_rules``
    keeps it equal.
    """
    where: dict[str, list[str]] = defaultdict(list)
    for path in RULE_FILES:
        if path != DOCS_RULES:
            for rule in alerts(path):
                where[rule["alert"]].append(_ids(path))
    assert {name: files for name, files in where.items() if len(files) > 1} == {}


def test_the_failure_rate_alerts_form_one_ladder():
    """#836 kept ``SagaHighFailureRate`` as the warning under ``SagaCriticalFailureRate``."""
    rules = {rule["alert"]: rule for rule in alerts(K8S_RULES)}
    assert rules["SagaHighFailureRate"]["labels"]["severity"] == "warning"
    assert rules["SagaCriticalFailureRate"]["labels"]["severity"] == "critical"


def _contract_alerts() -> list[list[str]]:
    text = SIGNALS_HISTORY.read_text(encoding="utf-8")
    section = text.split("\n## Alerts\n", 1)[1].split("\n## ", 1)[0]
    rows = [line.strip("|").split(" | ") for line in section.splitlines() if line.startswith("| `")]
    return [[cell.strip().strip("`") for cell in row] for row in rows]


@pytest.mark.parametrize("row", _contract_alerts(), ids=lambda row: row[0])
def test_the_contract_alerts_are_shipped_as_written(row: list[str]):
    """Each alert of the #733 contract is in its file with the contract's expression."""
    name, file, expr, duration, severity = row[:5]
    path = next(path for path in RULE_FILES if path.name == file and "k8s" in path.parts)
    rule = next(rule for rule in alerts(path) if rule["alert"] == name)
    assert _flat(rule["expr"]) == _flat(expr)
    assert rule.get("for", "0m") == duration
    assert rule["labels"]["severity"] == severity


def _slug(heading: str) -> str:
    """The anchor MkDocs gives a heading (Python-Markdown's ``toc`` slugify)."""
    if explicit := re.search(r"\{#([\w-]+)\}\s*$", heading):
        return explicit.group(1)
    text = unicodedata.normalize("NFKD", heading.replace("`", ""))
    text = re.sub(r"[^\w\s-]", "", text.encode("ascii", "ignore").decode()).strip().lower()
    return re.sub(r"[-\s]+", "-", text)


def runbook_sections() -> dict[str, str]:
    """The guide's sections by anchor: each heading's text up to the next heading."""
    sections: dict[str, str] = {}
    anchor = None
    in_code = False
    for line in ALERTING_GUIDE.read_text(encoding="utf-8").splitlines():
        in_code ^= line.startswith("```")
        if not in_code and (heading := re.match(r"#{2,6} (.+)", line)):
            anchor = _slug(heading.group(1))
            sections[anchor] = ""
        elif anchor:
            sections[anchor] += line + "\n"
    return sections


def test_the_slug_matches_mkdocs():
    assert _slug("Stalled sagas") == "stalled-sagas"
    assert _slug("`CDCConnectorDown`: the connector") == "cdcconnectordown-the-connector"
    assert _slug("Outbox lag {#lag}") == "lag"


@pytest.mark.parametrize("path", RULE_FILES, ids=_ids)
def test_every_runbook_link_opens_a_section_about_the_alert(path: Path):
    sections = runbook_sections()
    for rule in alerts(path):
        name, url = rule["alert"], rule["annotations"]["runbook_url"]
        assert url.startswith(RUNBOOKS), f"{name}: {url}"
        anchor = url.removeprefix(RUNBOOKS)
        assert anchor in sections, f"{name}: no section #{anchor} in {ALERTING_GUIDE.name}"
        assert f"`{name}`" in sections[anchor], f"{name}: section #{anchor} does not name it"


def test_the_guide_lists_every_alert():
    names = {rule["alert"] for path in RULE_FILES for rule in alerts(path)}
    text = ALERTING_GUIDE.read_text(encoding="utf-8")
    table = text.split("\n## Alerts reference\n", 1)[1].split("\n## ", 1)[0]
    listed = set(re.findall(r"^\| `(\w+)` \| `[\w-]+\.ya?ml`", table, flags=re.M))
    assert listed == names
