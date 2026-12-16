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
  ([Stalled sagas](../reference/metrics.md#stalled-sagas)).
- **Outbox, dead letter queue, CDC and brokers**: the outbox worker, which must serve
  its metrics too.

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

# Configure structured logging
logger = setup_saga_logging(
    level="INFO",
    json_format=True,  # JSON output for log aggregation
    correlation_id=True  # Add correlation IDs
)
```

### Log Format (JSON)

```json
{
  "timestamp": "2024-12-28T19:00:00.000Z",
  "level": "INFO",
  "logger": "sagaz.core",
  "message": "Saga OrderProcessing completed successfully",
  "saga_id": "abc-123",
  "saga_name": "OrderProcessing",
  "duration_ms": 45,
  "correlation_id": "req-xyz-789"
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

Export endpoint: `OTEL_EXPORTER_OTLP_ENDPOINT`

---

## Grafana Dashboards

### Available Dashboards

| Dashboard | File | Description |
|-----------|------|-------------|
| **Saga Overview** | `grafana-dashboard-main.json` | Saga executions, success rates, step durations |
| **Outbox Pattern** | `grafana-dashboard-outbox.json` | Outbox pending, throughput, latency, DLQ |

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

| Variable | Description | Default |
|----------|-------------|---------|
| `SAGAZ_METRICS_PORT` | Prometheus metrics port | `8000` |
| `SAGAZ_LOG_LEVEL` | Log level | `INFO` |
| `SAGAZ_LOG_JSON` | JSON log format | `false` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OpenTelemetry endpoint | - |
| `OTEL_SERVICE_NAME` | Service name for tracing | - |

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

---

*Last updated: December 2024*
