"""Every shipped Grafana dashboard queries metrics and labels that exist (#943)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.consistency._inventory import (
    ROOT,
    Metric,
    dashboards,
    parse_promql,
    prometheus_queries,
    registered_metrics,
)

#: Metrics other programs export, each with the reason.
EXTERNAL_METRICS = {
    "up": "Prometheus' own series per scrape target",
    "container_cpu_usage_seconds_total": "cAdvisor, through the kubelet",
    "container_memory_working_set_bytes": "cAdvisor, through the kubelet",
}
#: Labels Prometheus attaches to every scraped series (target labels).
TARGET_LABELS = {
    "job": "the scrape job",
    "instance": "the scrape target",
    "pod": "Kubernetes service discovery relabelling",
    "namespace": "Kubernetes service discovery relabelling",
    "container": "Kubernetes service discovery relabelling",
}
_SUFFIXES = {"histogram": ("_bucket", "_sum", "_count"), "summary": ("_sum", "_count")}


def _resolve(series: str, registered: dict[str, Metric]) -> Metric | None:
    """The metric a series name belongs to (``x_bucket`` is histogram ``x``'s)."""
    if series in registered:
        return registered[series]
    for metric in registered.values():
        for suffix in _SUFFIXES.get(metric.kind, ()):
            if series == metric.name + suffix:
                return metric
    return None


def _labels_of(metrics: list[Metric], series: set[str]) -> set[str]:
    labels = set(TARGET_LABELS)
    for metric in metrics:
        labels.update(metric.labels)
        if metric.kind == "histogram" and metric.name + "_bucket" in series:
            labels.add("le")
    return labels


def _problems(expr: str, legend: str) -> list[str]:
    registered = registered_metrics()
    parsed = parse_promql(expr)
    problems: list[str] = []
    known: list[Metric] = []
    for series in sorted(parsed.metrics):
        metric = _resolve(series, registered)
        if metric is not None:
            known.append(metric)
        elif series not in EXTERNAL_METRICS:
            problems.append(f"unknown metric {series}")
    if any(s in EXTERNAL_METRICS for s in parsed.metrics):
        return problems  # the labels of an external series are not ours to check
    for series, label in sorted(parsed.matchers):
        metric = _resolve(series, registered)
        if metric is not None and label not in _labels_of([metric], {series}):
            problems.append(f"{series} has no label {label}")
    available = _labels_of(known, parsed.metrics)
    for label in sorted(parsed.grouping):
        if label not in available:
            problems.append(f"no metric of the query has label {label} (by/without)")
    for label in sorted(set(re.findall(r"\{\{\s*(\w+)\s*\}\}", legend))):
        if label not in available | parsed.grouping:
            problems.append(f"legend uses label {label}, which the query does not have")
    return problems


def test_the_readers_find_what_they_look_for() -> None:
    found = {p.name for p in dashboards()}
    assert {"main-dashboard.json", "outbox-dashboard.json", "sagaz-flows.json"} <= found
    parsed = parse_promql(
        'histogram_quantile(0.95, sum(rate(x_bucket{a="1", b=~"$v"}[5m])) by (le, source))'
    )
    assert parsed.metrics == {"x_bucket"}
    assert parsed.matchers == {("x_bucket", "a"), ("x_bucket", "b")}
    assert parsed.grouping == {"le", "source"}
    assert _problems("sum by (retry_count) (sagaz_outbox_retry_attempts_total)", "") == [
        "no metric of the query has label retry_count (by/without)"
    ]
    assert _problems("sagaz_no_such_metric", "") == ["unknown metric sagaz_no_such_metric"]


@pytest.mark.parametrize(
    "dashboard", dashboards(), ids=lambda p: str(Path(p).relative_to(ROOT / "sagaz"))
)
def test_dashboard_queries_reference_existing_metrics_and_labels(dashboard: Path) -> None:
    problems = [
        f"{q.panel!r}: {problem} in {q.expr!r}"
        for q in prometheus_queries(dashboard)
        for problem in _problems(q.expr, q.legend)
    ]
    assert problems == []
