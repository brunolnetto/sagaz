# Sagaz Observability

How to collect sagaz's metrics, logs and traces, and load the shipped dashboards.

- Every metric, its labels and meaning, and the metrics each dashboard reads:
  [Metrics reference](../reference/metrics.md).
- The alert rules and their runbooks: [Alerting](alerting.md).
- The span model of saga tracing: [Tracing](tracing.md).

## Table of Contents

1. [Prometheus Metrics](#prometheus-metrics)
2. [Logging](#logging)
3. [OpenTelemetry Tracing](#opentelemetry-tracing)
4. [Grafana Dashboards](#grafana-dashboards)

---

## Prometheus Metrics

All metrics require `prometheus-client` to be installed (`pip install prometheus-client`).
A process exposes them on `/metrics` once it calls `start_metrics_server` (see the
[Quick Start](#quick-start-enabling-all-observability) below).

What each process emits:

- **Saga execution**: `MetricsSagaListener(metrics=PrometheusMetrics())` on your sagas.
- **Stalled sagas and sagas waiting for a person**: a `SagaStallMonitor` started in a
  process that owns the saga storage
  ([Stalled sagas](../reference/metrics.md#stalled-sagas)). In 3.0 the monitor still
  polls `SagaConfig.storage`, which no longer receives saga state (sagas record on the
  [saga log](../library/state/unified-saga-log.md)), so it reports no stalled or waiting
  sagas. Until it reads the log, list them with `sagaz saga list --saga-log-url URL
  --status executing` (or `compensating`, `forward_recovery`, `partially_committed`).
- **Outbox, dead letter queue, CDC and brokers**: the outbox worker, which serves them
  on `/metrics` of `METRICS_PORT` (8000), with `/health/live` and `/health/ready`.
- **Optimistic sending**: the process that runs your sagas, where events are committed.

The storage-derived gauges (`sagaz_outbox_lag_seconds`, `sagaz_dlq_depth`,
`sagaz_dlq_oldest_message_age_seconds`) are set every `OUTBOX_METRICS_INTERVAL`
seconds (30 by default) by every worker replica, which all report the same value:
aggregate them with `max`, never `sum`. See
[Where a value is computed](../reference/metrics.md#conventions).

---

## Logging

### Structured Logging

Sagaz provides structured JSON logging with correlation IDs:

```python
from sagaz.observability.monitoring import setup_saga_logging

# Configure structured logging on the "saga" logger, and get a SagaLogger
logger = setup_saga_logging(
    log_level="INFO",
    json_format=True,      # JSON output for log aggregation
    include_console=True,  # log to stderr
)
logger.saga_started("abc-123", "OrderProcessing", total_steps=2)
```

`setup_saga_logging` configures the `saga` logger, the one `SagaLogger` writes to; the
correlation id defaults to the saga id.

### Log Format (JSON)

```json
{
  "timestamp": "2024-12-28T19:00:00.000000+00:00",
  "level": "INFO",
  "logger": "saga",
  "message": "Saga started: OrderProcessing",
  "module": "logging",
  "function": "saga_started",
  "line": 136,
  "saga_id": "abc-123",
  "saga_name": "OrderProcessing",
  "step_name": null,
  "correlation_id": "abc-123"
}
```

### Log Sinks

The JSON logs can be shipped to:
- **ELK Stack** (Elasticsearch, Logstash, Kibana)
- **Loki** (Grafana's log aggregation)
- **CloudWatch Logs**
- **Datadog Logs**

Example Loki query:

```logql
{job="sagaz"} |= "saga_id" | json | saga_name="order-processing"
```

### Saga Listeners for Logging

```python
from sagaz import Saga, action
from sagaz import LoggingSagaListener

class OrderSaga(Saga):
    saga_name = "order"
    listeners = [LoggingSagaListener()]  # Auto-log all lifecycle events
    
    @action("step1")
    async def step1(self, ctx):
        return {}
```

**Lifecycle events logged:**
- `[SAGA] Starting: {saga_name} (id={saga_id})`
- `[STEP] Entering: {saga_name}.{step_name}`
- `[STEP] Success: {saga_name}.{step_name}`
- `[STEP] Failed: {saga_name}.{step_name} - {error}`
- `[COMPENSATION] Starting: {saga_name}.{step_name}`
- `[COMPENSATION] Complete: {saga_name}.{step_name}`
- `[SAGA] Completed: {saga_name} (id={saga_id})`
- `[SAGA] Failed: {saga_name} (id={saga_id}) - {error}`

---

## OpenTelemetry Tracing

### Setup

```python
from sagaz.observability.monitoring import setup_tracing, is_tracing_available

if is_tracing_available():
    tracer = setup_tracing(
        service_name="order-service",
        endpoint="http://jaeger:4317"  # OTLP endpoint
    )
```

### Saga Listener for Tracing

```python
from sagaz import Saga, action
from sagaz import TracingSagaListener

class OrderSaga(Saga):
    saga_name = "order"
    listeners = [TracingSagaListener()]
    
    @action("step1")
    async def step1(self, ctx):
        return {}
```

### Span Model

The spans `TracingSagaListener` creates, their names, parents and attributes are
described in [Tracing](tracing.md#span-model).

### Tracing Sinks

Spans can be exported over OTLP to:
- **Jaeger**
- **Zipkin**
- **Tempo** (Grafana)
- **Honeycomb**
- **Datadog APM**

Export endpoint: the `endpoint=` of `setup_tracing` (OTLP over gRPC). Without it,
`setup_tracing` installs no exporter.

---

## Grafana Dashboards

### Available Dashboards

| Dashboard | File | Description |
|-----------|------|-------------|
| **Saga Overview** | `dashboards/main-dashboard.json` | Saga executions, success rates, step durations |
| **Outbox Pattern** | `dashboards/outbox-dashboard.json` | Outbox pending, throughput, latency, DLQ |
| **Logs** | `grafana-dashboard-logs.json` | Loki log panels |

The files are under `sagaz/deployment/resources/k8s/monitoring/`.

The panels of each dashboard and the metrics they read are listed in
[Dashboards](../reference/metrics.md#dashboards).

### Importing Dashboards

```bash
# Copy to Grafana provisioning directory
cp sagaz/deployment/resources/k8s/monitoring/dashboards/*.json \
   sagaz/deployment/resources/k8s/monitoring/grafana-dashboard-logs.json \
   /etc/grafana/provisioning/dashboards/
```

---

## Alerting Rules

The alert rules sagaz ships, how to load them, and a runbook for each alert are in
[Alerting](alerting.md).

---

## Quick Start: Enabling All Observability

```python
from sagaz import Saga, action
from sagaz import LoggingSagaListener, MetricsSagaListener, TracingSagaListener
from sagaz.observability.monitoring.prometheus import PrometheusMetrics, start_metrics_server

# 1. Start Prometheus metrics server
start_metrics_server(port=8000)

# 2. Create metrics instance
metrics = PrometheusMetrics()

# 3. Configure saga with all observability
class OrderSaga(Saga):
    saga_name = "order-processing"
    listeners = [
        LoggingSagaListener(),  # Structured logging
        MetricsSagaListener(metrics=metrics),  # Prometheus metrics
        TracingSagaListener(),  # OpenTelemetry tracing
    ]
    
    @action("step1")
    async def step1(self, ctx):
        return {}
```

### Environment Variables

In your own process, the library reads no environment variable for these: pass the port
to `start_metrics_server(port=)`, the level and format to
`setup_saga_logging(log_level=, json_format=)`, and the service name and endpoint to
`setup_tracing(service_name=, endpoint=)`. `OTEL_SERVICE_NAME` and
`OTEL_EXPORTER_OTLP_ENDPOINT` apply only to a tracer provider you configure yourself.

The outbox worker process (`python -m sagaz.core.outbox.worker`) reads them from its
environment:

| Variable | Description | Default |
|----------|-------------|---------|
| `METRICS_PORT` | Port of `/metrics`, `/health/live` and `/health/ready`; `0` serves nothing | `8000` |
| `LOG_LEVEL` | Log level | `INFO` |
| `LOG_FORMAT` | `text` or `json` | `text` |

Since 3.0 it no longer reads the older names `SAGAZ_METRICS_PORT`, `SAGAZ_LOG_LEVEL` and
`SAGAZ_LOG_JSON`. See the
[configuration reference](../reference/configuration.md#logging-and-http).

---

## Development Tracking Checklist

Use this checklist to verify observability is working:

### Metrics
- [ ] Prometheus server accessible at `/metrics` endpoint
- [ ] `sagaz_saga_execution_total` incrementing on saga runs
- [ ] `sagaz_saga_step_duration_seconds` showing latency buckets
- [ ] `sagaz_outbox_published_events_total` tracking event publishing
- [ ] Grafana dashboards displaying data

### Logging
- [ ] JSON logs parsing correctly in log aggregator
- [ ] Correlation IDs present in logs
- [ ] All saga lifecycle events logged

### Tracing
- [ ] Traces appearing in Jaeger/Zipkin/Tempo
- [ ] Spans correctly nested (saga -> steps)
- [ ] Step durations matching metrics
