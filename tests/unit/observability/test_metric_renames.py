"""Every metric is named ``sagaz_*`` (#572); the pre-2.6.0 names are gone in 3.0 (#690)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, generate_latest

from sagaz.core.types import SagaStatus
from sagaz.observability.monitoring.prometheus import PrometheusMetrics


def samples(registry: CollectorRegistry) -> dict[str, float]:
    text = generate_latest(registry).decode()
    return {
        line.rsplit(" ", 1)[0]: float(line.rsplit(" ", 1)[1])
        for line in text.splitlines()
        if line and not line.startswith("#") and "_created" not in line
    }


def test_prometheus_metrics_are_named_sagaz_saga_only(monkeypatch):
    monkeypatch.setenv("SAGAZ_METRICS_OLD_NAMES", "1")  # the setting is gone: no effect
    registry = CollectorRegistry()
    PrometheusMetrics(registry=registry).record_execution("order", SagaStatus.COMPLETED, 0.2)
    names = {name.split("{")[0] for name in samples(registry)}
    assert 'sagaz_saga_execution_total{saga_name="order",status="completed"}' in samples(registry)
    assert not any(name.startswith("saga_") for name in names)


def test_a_custom_prefix_is_left_alone():
    registry = CollectorRegistry()
    PrometheusMetrics(prefix="shop", registry=registry).record_execution(
        "order", SagaStatus.COMPLETED, 0.2
    )
    assert {name.split("{")[0] for name in samples(registry)} <= {
        "shop_execution_total",
        "shop_execution_duration_seconds_bucket",
        "shop_execution_duration_seconds_count",
        "shop_execution_duration_seconds_sum",
        "shop_active_count",
    }


def test_the_library_registers_outbox_and_inbox_metrics_as_sagaz_only():
    from prometheus_client import REGISTRY

    import sagaz.core.outbox.consumer_inbox
    import sagaz.core.outbox.optimistic_publisher
    import sagaz.core.outbox.worker  # noqa: F401 - registers the worker's metrics

    names = {metric.name for metric in REGISTRY.collect()}
    assert len({n for n in names if n.startswith(("sagaz_outbox_", "sagaz_inbox_"))}) == 17
    assert not {n for n in names if n.startswith(("outbox_", "consumer_inbox_"))}
