# Configuration Reference

Complete reference of all configuration options for Sagaz.

## Environment Variables

### Database

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `DATABASE_URL` | PostgreSQL connection string | **Required** | `postgresql://user:pass@host:5432/db` |

### Broker

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `BROKER_TYPE` | Broker type | `kafka` | `kafka`, `rabbitmq` |
| `KAFKA_BOOTSTRAP_SERVERS` | Kafka brokers | - | `kafka:9092` |
| `KAFKA_TOPIC` | Kafka topic | `saga-events` | `my-events` |
| `RABBITMQ_URL` | RabbitMQ connection | - | `amqp://user:pass@host:5672/` |
| `RABBITMQ_EXCHANGE` | RabbitMQ exchange | `saga-events` | `my-exchange` |

### Worker

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `WORKER_ID` | Unique worker identifier | Auto-generated | `worker-001` |
| `OUTBOX_BATCH_SIZE` | Events per batch | `100` | `500` |
| `OUTBOX_POLL_INTERVAL` | Seconds between polls | `1.0` | `0.5` |
| `OUTBOX_MAX_RETRIES` | Publish attempts before an event is dead-lettered | `10` | `5` |
| `OUTBOX_CLAIM_TIMEOUT` | Seconds before a claimed event is considered stuck | `300` | `120` |
| `OUTBOX_OPTIMISTIC` | Publish right after the commit | `true` | `false` |
| `OUTBOX_OPTIMISTIC_TIMEOUT_MS` | Timeout of that publish | `500` | `200` |
| `OUTBOX_ARCHIVE_DAYS` | Days to keep sent events | `7` | `30` |
| `SAGAZ_CDC_SWEEP_INTERVAL` / `SAGAZ_CDC_SWEEP_MIN_AGE` | CDC mode sweep (seconds; interval `0` disables it) | `30` / `30` | `60` / `120` |
| `OUTBOX_METRICS_INTERVAL` | Seconds between the health poll's reads of the backlog (outbox lag, DLQ age and depth); `0` disables it | `30` | `15` |

The worker and `OutboxConfig.from_env()` read the same variables (#773). `BATCH_SIZE`,
`POLL_INTERVAL` and `MAX_RETRIES`, the names the worker read before 2.6.1, still work
with a deprecation warning until 3.0.
Booleans read true/false, 1/0, yes/no or on/off, as `SagaConfig.from_env()` does. A value
that cannot be read raises `ValueError` naming the variable, before the worker starts
(#806).

### Logging

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `LOG_LEVEL` | Logging level | `INFO` | `DEBUG`, `WARNING` |
| `LOG_FORMAT` | Log format | `text` | `json` |

### Observability

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `METRICS_PORT` | Prometheus metrics port | `8000` | `9090` |
| `OTEL_ENABLED` | Enable OpenTelemetry | `false` | `true` |
| `OTEL_SERVICE_NAME` | Service name | `sagaz-outbox-worker` | `my-worker` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP endpoint | - | `http://jaeger:4318` |

---

## Kubernetes ConfigMap

Default configuration in `k8s/base/configmap.yaml`:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: outbox-worker-config
  namespace:sagaz
data:
  # Outbox worker (OutboxConfig.from_env, #773)
  OUTBOX_BATCH_SIZE: "100"
  OUTBOX_POLL_INTERVAL: "1.0"
  OUTBOX_MAX_RETRIES: "10"
  # Seconds before a claimed event is considered stuck
  OUTBOX_CLAIM_TIMEOUT: "300"
  # Optimistic publish right after the commit
  OUTBOX_OPTIMISTIC: "true"
  OUTBOX_OPTIMISTIC_TIMEOUT_MS: "500"
  
  # Logging
  LOG_LEVEL: "INFO"
  LOG_FORMAT: "json"
  
  # Metrics
  METRICS_PORT: "8000"
  METRICS_PATH: "/metrics"
  
  # Health checks
  HEALTH_PORT: "8000"
  HEALTH_LIVE_PATH: "/health/live"
  HEALTH_READY_PATH: "/health/ready"
```

---

## Python Configuration

### OutboxConfig

```python
from sagaz.core.outbox import OutboxConfig

config = OutboxConfig(
    batch_size=100,              # Events per batch
    poll_interval_seconds=1.0,    # Poll frequency
    max_retries=5,               # Max publish retries
    claim_timeout_seconds=300,   # Stuck claim timeout
)
```

### KafkaBrokerConfig

```python
from sagaz.core.outbox.brokers.kafka import KafkaBrokerConfig

config = KafkaBrokerConfig(
    bootstrap_servers="kafka:9092",
    topic="saga-events",
    acks="all",                  # Wait for all replicas
    compression_type="gzip",     # Compress messages
    batch_size=16384,            # Batch size in bytes
    linger_ms=5,                 # Batch wait time
)
```

### RabbitMQBrokerConfig

```python
from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBrokerConfig

config = RabbitMQBrokerConfig(
    url="amqp://user:pass@localhost:5672/",
    exchange_name="saga-events",
    exchange_type="topic",       # topic, direct, fanout
    durable=True,                # Survive broker restart
    delivery_mode=2,             # Persistent messages
)
```

---

### SagaConfig and validation

`SagaConfig` and the configuration classes above check their values when they are built
(#730). An invalid value raises `ValueError` (a value out of range, an unknown choice) or
`TypeError` (an object of the wrong kind), naming the field and the value:

```python
SagaConfig(storage_layout="unifed")
# ValueError: SagaConfig.storage_layout must be one of ['classic', 'unified'], not 'unifed'
OutboxConfig(batch_size=0)
# ValueError: OutboxConfig.batch_size must be an integer > 0, not 0
```

| Setting | Valid values |
|---------|--------------|
| `SagaConfig.storage` | a `SagaStorage` (not a URL: use `create_storage()`), or `None` |
| `SagaConfig.default_timeout`, `listener_timeout` | a number > 0 (`listener_timeout` may be `None`) |
| `SagaConfig.default_max_retries` | an integer >= 0 |
| `SagaConfig.failure_grace_period` | a number >= 0 |
| `SagaConfig.storage_layout` / `storage_strategy` | `classic`, `unified` / `snapshot`, `event_sourced` |
| `SagaConfig.replay_config` | a `ReplayConfig`; enabling snapshots needs `snapshot_storage` |
| `OutboxConfig.batch_size`, `poll_interval_seconds`, `claim_timeout_seconds` | > 0 |
| `OutboxConfig.max_retries`, `archive_after_days`, `cdc_sweep_min_age_seconds` | >= 0 |
| `OutboxConfig.metrics_poll_interval_seconds` | > 0, or `None` (no health poll) |
| `BrokerConfig.retry_count`, `retry_backoff_seconds` | >= 0; the timeouts > 0 |
| `KafkaBrokerConfig.linger_ms` | an integer >= 0 |
| `RabbitMQBrokerConfig.prefetch_count`, `heartbeat` | an integer >= 0 (0: no limit, no heartbeat) |
| `RedisBrokerConfig.max_stream_length`, `block_timeout_ms` | an integer > 0 |
| `ReplayConfig.retention_days` / `compression` | an integer > 0 / `None`, `zstd`, `gzip` |
| `list_sagas(limit=, offset=)` | integers >= 0 |

`SagaConfig.from_file()` refuses a key `sagaz.yaml` does not know, with a hint
(`default_timout` → `execution.default_timeout`). Execution defaults go under
`execution:` (or `config:`, as `sagaz init` writes them).

A separate outbox store goes under `outbox_storage:`, in the shape of `storage:` (#807):

```yaml
storage:
  type: postgresql
  connection: {url: "postgresql://app@db/sagaz"}
outbox_storage:            # optional: without it, the outbox uses the saga storage
  type: postgresql         # postgresql, redis, sqlite or memory
  connection: {url: "postgresql://app@outbox-db/outbox"}
```

Without the section, the outbox storage is derived from `storage:` and uses its
database. Writing an event atomically with your own business data needs the outbox on
that data's database, written with the same connection; a separate store cannot offer
it. See [execution guarantees](execution-guarantees.md#what-commits-atomically).

---

## Resource Limits

### Kubernetes Resources

```yaml
resources:
  requests:
    cpu: "200m"
    memory: "256Mi"
  limits:
    cpu: "1000m"
    memory: "1Gi"
```

### Connection Pool Sizing

| Deployment Size | DB Pool | Workers |
|-----------------|---------|---------|
| Small (dev) | 5-10 | 3 |
| Medium | 20-30 | 10 |
| Large | 50-100 | 20+ |

---

## Tuning for Throughput

### High Throughput

```yaml
# configmap.yaml
data:
  OUTBOX_BATCH_SIZE: "500"
  OUTBOX_POLL_INTERVAL: "0.5"
```

### Low Latency

```yaml
data:
  OUTBOX_BATCH_SIZE: "10"
  OUTBOX_POLL_INTERVAL: "0.1"
```

### Resource Conservation

```yaml
data:
  OUTBOX_BATCH_SIZE: "50"
  OUTBOX_POLL_INTERVAL: "5.0"
```

---

## Prometheus Metrics

Exposed at `/metrics`:

| Metric | Type | Description |
|--------|------|-------------|
| `outbox_events_processed_total` | Counter | Total events processed |
| `outbox_events_failed_total` | Counter | Total events failed |
| `outbox_events_dead_lettered_total` | Counter | Events in dead letter |
| `sagaz_outbox_batch_size` | Histogram | Batch sizes |
| `sagaz_outbox_publish_duration_seconds` | Histogram | Publish latency |
| `outbox_pending_events` | Gauge | Current pending count |

---

## Related

- [Kubernetes Deployment](../infrastructure/deployment/kubernetes.md)
- [Benchmarking Guide](../operations/performance/benchmarking.md)
- [Architecture Overview](../architecture/overview.md)
