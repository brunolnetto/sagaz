"""End-to-end check of the ``local/observability`` template (#866).

This script is the application: it serves Prometheus metrics on port 8000 and
exports traces to Jaeger over OTLP, then runs an order saga that completes and one
that compensates. Prometheus must scrape both outcomes and load the sagaz alert
rules, Alertmanager must be connected, Jaeger must hold the traces, Loki must
receive container logs from promtail, and Grafana must have the sagaz dashboards.
"""

from __future__ import annotations

import asyncio
import os
import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any

from _common import check, eventually, http_json, run_orders

from sagaz.core.config import SagaConfig
from sagaz.core.listeners import MetricsSagaListener, TracingSagaListener
from sagaz.observability.monitoring.prometheus import PrometheusMetrics, start_metrics_server
from sagaz.observability.monitoring.tracing import setup_tracing

PROMETHEUS = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
JAEGER = os.getenv("JAEGER_URL", "http://localhost:16686")
LOKI = os.getenv("LOKI_URL", "http://localhost:3100")
GRAFANA = os.getenv("GRAFANA_URL", "http://localhost:3000")
SERVICE = "sagaz-template-e2e"


def query(base: str, path: str, **params: str) -> Any:
    return http_json(f"{base}{path}?{urllib.parse.urlencode(params)}")


async def scraped_outcomes() -> set[str] | None:
    """The statuses Prometheus has scraped for the order saga, once both are there."""
    result = query(
        PROMETHEUS, "/api/v1/query", query='sagaz_saga_execution_total{saga_name="order"}'
    )
    statuses = {series["metric"]["status"] for series in result["data"]["result"]}
    return statuses if {"completed", "rolled_back"} <= statuses else None


async def traces() -> set[str] | None:
    """The trace ids Jaeger holds for the service (its API v3), once there are two."""
    services = http_json(f"{JAEGER}/api/v3/services").get("services") or []
    if SERVICE not in services:
        msg = f"Jaeger knows the services {services}"
        raise LookupError(msg)
    now = datetime.now(UTC)
    found = query(
        JAEGER,
        "/api/v3/traces",
        **{
            "query.service_name": SERVICE,
            "query.start_time_min": (now - timedelta(hours=1)).isoformat(),
            "query.start_time_max": (now + timedelta(minutes=1)).isoformat(),
        },
    )
    ids = {
        span["traceId"]
        for resource in found["result"]["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    }
    return ids if len(ids) >= 2 else None


async def rule_groups() -> set[str] | None:
    groups = {g["name"] for g in http_json(f"{PROMETHEUS}/api/v1/rules")["data"]["groups"]}
    return groups or None


async def alertmanagers() -> list[dict[str, Any]] | None:
    active = http_json(f"{PROMETHEUS}/api/v1/alertmanagers")["data"]["activeAlertmanagers"]
    return active or None


async def container_logs() -> list[dict[str, Any]] | None:
    streams = query(LOKI, "/loki/api/v1/query_range", query='{job="containers"}', limit="5")
    return streams["data"]["result"] or None


async def dashboards() -> set[str] | None:
    uids = {d["uid"] for d in http_json(f"{GRAFANA}/api/search?type=dash-db")}
    return uids if {"sagaz-saga-monitoring", "sagaz-logs"} <= uids else None


async def main() -> None:
    from opentelemetry import trace
    from prometheus_client import REGISTRY

    start_metrics_server(port=8000)
    tracer = setup_tracing(SERVICE, endpoint=os.getenv("OTLP_ENDPOINT", "http://localhost:4317"))
    config = SagaConfig(
        # PrometheusMetrics() alone registers its metrics nowhere: pass the registry
        # that start_metrics_server serves.
        metrics=MetricsSagaListener(metrics=PrometheusMetrics(registry=REGISTRY)),
        tracing=TracingSagaListener(tracer),
        logging=False,
        default_max_retries=0,
    )
    await run_orders(config, "obs")
    trace.get_tracer_provider().force_flush()  # export the spans now

    statuses = await eventually(scraped_outcomes, "Prometheus to scrape the saga outcomes")
    check({"completed", "rolled_back"} <= statuses, f"Prometheus scraped {sorted(statuses)}")
    groups = await eventually(rule_groups, "the alert rules")
    check("sagaz.saga_execution" in groups, f"Prometheus loaded {len(groups)} sagaz rule groups")
    await eventually(alertmanagers, "Prometheus to discover Alertmanager")
    check(True, "Prometheus sends alerts to Alertmanager")
    found = await eventually(traces, "the traces in Jaeger")
    check(len(found) >= 2, f"Jaeger holds {len(found)} traces of {SERVICE}")
    await eventually(container_logs, "container logs in Loki")
    check(True, "promtail ships container logs to Loki")
    uids = await eventually(dashboards, "the Grafana dashboards")
    check(True, f"Grafana provisioned {sorted(uids)}")


if __name__ == "__main__":
    asyncio.run(main())
