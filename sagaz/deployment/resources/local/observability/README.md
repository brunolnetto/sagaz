# Observability template

Metrics, alerts, logs and traces for an application that runs sagas. The alert rules
and the Grafana dashboards are the ones shipped for Kubernetes, mounted from
[`../../k8s/monitoring/`](../../k8s/monitoring/): copy that directory along if you copy
this one.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `prometheus` | `prom/prometheus:v3.17.0` | yes | scrapes your application at `host.docker.internal:8000`, evaluates `k8s/monitoring/alertmanager-rules.yml` (port 9090) |
| `alertmanager` | `prom/alertmanager:v0.35.1` | yes | receives the alerts; its default configuration notifies nobody (port 9093) |
| `loki` | `grafana/loki:3.7.11` | yes | stores logs (port 3100) |
| `promtail` | `grafana/promtail:3.6.11` | yes | ships the log files of the host's Docker containers to Loki |
| `jaeger` | `jaegertracing/jaeger:2.23.0` | yes | receives traces over OTLP (4317 gRPC, 4318 HTTP), UI on 16686 |
| `grafana` | `grafana/grafana:13.4.0` | yes | the datasources above and the sagaz dashboards (port 3000) |

Each service covers one signal; drop the ones you do not use. **Optional:** an
Alertmanager configuration with your receivers (mount it at
`/etc/alertmanager/alertmanager.yml`), persistent volumes, Tempo instead of Jaeger,
Grafana Alloy instead of promtail (which Grafana no longer develops).

## Run it

```bash
docker compose up -d --wait
```

In your application, serve the metrics and export the traces:

```python
from sagaz import SagaConfig
from sagaz.core.listeners import MetricsSagaListener, TracingSagaListener
from sagaz.observability.monitoring.prometheus import PrometheusMetrics, start_metrics_server
from sagaz.observability.monitoring.tracing import setup_tracing
from prometheus_client import REGISTRY

start_metrics_server(port=8000)
config = SagaConfig(
    # Pass the registry that start_metrics_server serves.
    metrics=MetricsSagaListener(metrics=PrometheusMetrics(registry=REGISTRY)),
    tracing=TracingSagaListener(setup_tracing("my-service", endpoint="http://localhost:4317")),
)
```

This needs the `prometheus` and `tracing` extras. Open Grafana at
<http://localhost:3000> and Jaeger at <http://localhost:16686>. Stop it with
`docker compose down -v`.

## End-to-end check

`scripts/template_e2e/observability.py` (run by
`.github/workflows/deployment-templates.yml`) is the application: it runs an order saga
that completes and one that compensates. It asserts that Prometheus scraped both
outcomes of `sagaz_saga_execution_total` and loaded the sagaz rule groups, that
Prometheus discovered Alertmanager, that Jaeger holds both traces, that Loki received
container logs from promtail, and that Grafana provisioned the `sagaz-saga-monitoring`
and `sagaz-logs` dashboards.
