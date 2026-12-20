"""Every metric an alert rule, a dashboard or a docs example queries is one sagaz registers.

Four Kubernetes alerts queried metrics sagaz never emitted, so they could never fire,
and nothing noticed (#617). This test reads every PromQL expression the repository ships
(alert rules, the Prometheus panels of the Grafana dashboards, and the PromQL examples
of the docs) and checks each metric name against the metrics the library registers.

There is no allowance for a metric that is "coming": epic #637 emptied that list
(``NOT_EMITTED_YET``), and #737 removed it. A new alert lands with its metric, or not
at all.
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit.observability.alert_files import rule_documents, rule_files

pytest.importorskip("prometheus_client")

ROOT = Path(__file__).resolve().parents[3]
RESOURCES = ROOT / "sagaz" / "deployment" / "resources"

RULE_FILES = rule_files()
DASHBOARD_FILES = sorted(
    path for path in RESOURCES.rglob("*.json") if '"panels"' in path.read_text(encoding="utf-8")
)

#: Metrics other exporters own: the dashboards and alerts may query them.
EXTERNAL = {
    "up": "Prometheus's own scrape health",
    "kube_deployment_spec_replicas": "kube-state-metrics",
    "container_cpu_usage_seconds_total": "cAdvisor, through the kubelet",
    "container_memory_working_set_bytes": "cAdvisor, through the kubelet",
    "container_spec_memory_limit_bytes": "cAdvisor, through the kubelet",
}

METRICS_DOC = ROOT / "docs" / "reference" / "metrics.md"
#: Docs whose PromQL examples are checked. ADRs, plans and the archive describe designs,
#: some never built, and are left out.
DOC_PAGES = sorted(
    path
    for path in (ROOT / "docs").rglob("*.md")
    if not {"archive", "architecture", "planning"} & set(path.relative_to(ROOT / "docs").parts)
)

#: Modules that create sagaz's metrics when imported.
METRIC_MODULES = [
    "sagaz.core.outbox._worker_metrics",
    "sagaz.core.outbox._worker_cdc",
    "sagaz.core.outbox._worker_health",
    "sagaz.core.outbox.brokers._metrics",
    "sagaz.core.outbox.consumer_inbox",
    "sagaz.core.outbox.optimistic_publisher",
    "sagaz.choreography._dispatch",
    "sagaz.choreography._listener_dispatch",
    "sagaz.choreography._retention",
    "sagaz.core.regions.coordinator",
    "sagaz.core.storage.event_store.recorder",
    "sagaz.core.storage._error_metrics",
    "sagaz.core.storage._pool_metrics",
    "sagaz.observability.monitoring.saga_stall",
]

_KEYWORDS = {
    "and", "or", "unless", "bool", "offset", "by", "without", "on", "ignoring",
    "group_left", "group_right", "inf", "nan",
}  # fmt: skip
_SUFFIXES = {
    "counter": ("_total", "_created"),
    "histogram": ("_bucket", "_sum", "_count", "_created"),
    "summary": ("_sum", "_count", "_created"),
}


class _NoHistory:
    def read(self) -> Any:
        msg = "no Iceberg table in this test"
        raise LookupError(msg)


class _IdleExporter:
    def metrics(self) -> dict[str, Any]:
        return {"exporter": "test", "exported": 0, "errors": 0, "lag_seconds": None}


def registered_metrics() -> set[str]:
    """Every series name the library can emit."""
    from prometheus_client import REGISTRY, CollectorRegistry

    from sagaz.integrations.iceberg_metrics import ExporterCollector, IcebergFlowCollector
    from sagaz.observability.monitoring.prometheus import PrometheusMetrics

    for module in METRIC_MODULES:
        importlib.import_module(module)
    own = CollectorRegistry()
    PrometheusMetrics(registry=own)
    families = [
        *REGISTRY.collect(),
        *own.collect(),
        # Collectors the analytics exporter registers; stubs give their metric families.
        *IcebergFlowCollector(_NoHistory()).collect(),
        *ExporterCollector(_IdleExporter()).collect(),
    ]
    names = set()
    for family in families:
        names.add(family.name)
        names.update(family.name + suffix for suffix in _SUFFIXES.get(family.type, ()))
    return names


def expressions(path: Path) -> Iterator[str]:
    """The PromQL expressions in a rules file or a Grafana dashboard."""
    if path.suffix == ".json":
        yield from _dashboard_exprs(json.loads(path.read_text(encoding="utf-8")))
        return
    for document in rule_documents(path):
        yield from _values(document, "expr")


def _values(node: Any, key: str) -> Iterator[str]:
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key and isinstance(value, str):
                yield value
            else:
                yield from _values(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _values(item, key)


def _dashboard_exprs(node: Any, source: str = "") -> Iterator[str]:
    """``expr`` of Prometheus targets; Loki targets (LogQL) are skipped."""
    if isinstance(node, dict):
        datasource = node.get("datasource", source)
        if isinstance(datasource, dict):
            datasource = f"{datasource.get('type', '')} {datasource.get('uid', '')}"
        datasource = str(datasource or "")
        if "loki" not in datasource.lower() and isinstance(node.get("expr"), str):
            yield node["expr"]
        for value in node.values():
            yield from _dashboard_exprs(value, datasource)
    elif isinstance(node, list):
        for item in node:
            yield from _dashboard_exprs(item, source)


def metric_names(expr: str) -> set[str]:
    """The metric names a PromQL expression selects."""
    text = re.sub(r'"(?:\\.|[^"\\])*"', '""', expr)  # strings
    text = re.sub(r"#.*", " ", text)  # comments
    text = re.sub(r"\{[^}]*\}", " ", text)  # label matchers
    text = re.sub(r"\[[^\]]*\]", " ", text)  # ranges
    text = re.sub(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", text)
    text = re.sub(r"\$\{?\w+\}?", " ", text)  # Grafana variables
    names = set()
    for match in re.finditer(r"(?<![\w.])([A-Za-z_:][\w:]*)(\s*\()?", text):
        name, call = match.groups()
        if not call and name.lower() not in _KEYWORDS:
            names.add(name)
    return names


def test_the_parser_finds_metrics_and_skips_the_rest():
    expr = (
        "histogram_quantile(0.95, sum by (le, saga_name) (rate(sagaz_saga_step_duration_seconds_bucket"
        '{status="failed", job=~"$job"}[5m]))) > 1 and on (pod) up offset 1h'
    )
    assert metric_names(expr) == {"sagaz_saga_step_duration_seconds_bucket", "up"}


def queried(path: Path) -> set[str]:
    return {name for expr in expressions(path) for name in metric_names(expr)}


#: Files with PromQL: a dashboard made only of Loki (LogQL) panels has none.
PROMQL_FILES = [path for path in RULE_FILES + DASHBOARD_FILES if queried(path)]


@pytest.fixture(scope="module")
def registered() -> set[str]:
    return registered_metrics()


@pytest.mark.parametrize("path", PROMQL_FILES, ids=lambda path: str(path.relative_to(ROOT)))
def test_every_queried_metric_is_registered(path: Path, registered: set[str]):
    assert sorted(queried(path) - registered - set(EXTERNAL)) == []


def test_the_rules_and_dashboards_are_all_checked():
    found = {str(path.relative_to(ROOT)) for path in PROMQL_FILES}
    assert found >= {
        "sagaz/deployment/resources/k8s/monitoring/alerts/postgres-alerts.yaml",
        "sagaz/deployment/resources/k8s/monitoring/alertmanager-rules.yml",
        "docs/operations/alertmanager-rules.yml",
        "sagaz/deployment/resources/k8s/monitoring/dashboards/main-dashboard.json",
        "sagaz/deployment/resources/k8s/monitoring/dashboards/outbox-dashboard.json",
    }


def test_rules_and_dashboards_use_the_canonical_names():
    """No pre-2.6.0 name (``outbox_*``, ``saga_*``...), which 3.0 stops emitting (#690)."""
    everything = set().union(*(queried(path) for path in PROMQL_FILES))
    assert sorted(n for n in everything - set(EXTERNAL) if not n.startswith("sagaz_")) == []


def doc_examples(page: Path) -> Iterator[str]:
    """The PromQL of a docs page: ``promql`` blocks, and ``expr``/``query`` in YAML or JSON."""
    text = page.read_text(encoding="utf-8").replace("\r\n", "\n")
    for lang, body in re.findall(r"^```(\w*)\n(.*?)^```", text, flags=re.M | re.S):
        if lang == "promql":
            yield body
        elif lang in {"yaml", "yml", "json"}:
            try:
                parsed = list(yaml.safe_load_all(body))  # JSON is YAML
            except yaml.YAMLError:
                continue  # an excerpt, not a document
            for key in ("expr", "query"):
                yield from _values(parsed, key)


def test_docs_examples_query_registered_metrics(registered: set[str]):
    examples = {page: [e for e in doc_examples(page) if "sagaz_" in e] for page in DOC_PAGES}
    unknown = {
        str(page.relative_to(ROOT)): sorted(name)
        for page, exprs in examples.items()
        if (name := {n for e in exprs for n in metric_names(e)} - registered - set(EXTERNAL))
    }
    assert unknown == {}
    checked = {page.name for page, exprs in examples.items() if exprs}
    assert checked >= {"alerting.md", "dead-letter-queue.md", "cdc.md", "consumer-inbox.md"}


def test_every_contract_metric_is_registered(registered: set[str]):
    """Every signal of the #733 contract is emitted: the epic (#637) is done (#737)."""
    text = METRICS_DOC.read_text("utf-8")
    contract = text.split("\n## Signals contract\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(sagaz_\w+)` \| (?:gauge|counter) \|", contract, re.M)
    assert len(rows) == 11
    assert sorted(set(rows) - registered) == []
