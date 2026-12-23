# Configuration Reference

Complete reference of all configuration options for Sagaz: `SagaConfig`, then the
outbox worker's environment variables and configuration classes.

## SagaConfig

`SagaConfig` holds the settings every saga inherits: storage, broker, observability and
execution defaults. How to set it up: [the configuration guide](../library/configuration.md).

### SagaConfig options

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `storage` | `SagaStorage` | `InMemorySagaStorage()` | Saga state persistence backend |
| `outbox_storage` | `OutboxStorage` | Auto-derived | Outbox event storage (derived from saga storage if not set) |
| `broker` | `BaseBroker` | `None` | Message broker for outbox pattern |
| `metrics` | `bool \| MetricsSagaListener` | `True` | Enable Prometheus metrics |
| `tracing` | `bool \| TracingSagaListener` | `False` | Enable OpenTelemetry tracing |
| `logging` | `bool \| LoggingSagaListener` | `True` | Enable structured logging |
| `default_timeout` | `float` | `60.0` | Default step timeout in seconds |
| `default_max_retries` | `int` | `3` | Default retry count for failed steps |
| `retry_max_delay` | `float \| None` | `None` (30 s) | The longest wait between two attempts of a step; the waits double from the saga's `retry_backoff_base` (0.01 s) |
| `compensation_backoff_base` | `float \| None` | `None` (0.5 s) | The first wait between a compensation's attempts, doubled after each; longer than a step's, so 3 retries outlast a short outage. `@compensate(retry_backoff_base=)` sets one compensation's |
| `compensation_max_delay` | `float \| None` | `None` (30 s) | The longest wait between a compensation's attempts; `@compensate(retry_max_delay=)` sets one compensation's |
| `failure_strategy` | `str` | `"FAIL_FAST_WITH_GRACE"` | What the other steps of a parallel level do when one fails: see [Parallel failure strategies](#parallel-failure-strategies) |
| `failure_grace_period` | `float` | `2.0` | Seconds `FAIL_FAST_WITH_GRACE` gives the steps still running to finish |
| `extra_listeners` | `list` | `[]` | Listeners added to the logging, metrics, tracing and outbox ones (a saga class's `listeners` attribute replaces them all instead; `saga.add_listener()` adds to one saga) |
| `listener_timeout` | `float \| None` | `5.0` | Seconds an async listener call may take before it is cancelled, logged and skipped; `None` waits as long as it takes |
| `listener_dispatch` | `str` | `"inline"` | `"queued"` makes listener calls through a bounded queue, off the steps' path (#851) |
| `listener_queue_size` | `int` | `1000` | Calls pending before a step waits for room (`"queued"`) |
| `listener_drain_timeout` | `float \| None` | `10.0` | Seconds `drain_listeners(config, stop=True)` waits for the queue |
| `recovery_claim_lease` | `float` | `60.0` | Seconds a claim on a resume or resolve decision holds on the classic storage before another request may take it over: see [One operator wins](saga-lifecycle.md#one-operator-wins) |
| `tolerate_persistence_errors` | `bool` | `False` | `False`: a failure to save the saga state, or to record a transition on the unified saga log, raises `SagaPersistenceError` (the saga stops and compensates what ran). `True`: log it and go on |
| `storage_manager` | `StorageManager` | `None` | Alternative to `storage` + `outbox_storage`: both are taken from the manager |
| `tenant_registry` | `TenantRegistry` | `None` | Resolves the tenant ids given to `Saga.run(tenant_context=...)`: see [multi-tenancy](../library/orchestration/multi-tenancy.md) |
| `storage_strategy` | `str` | `"snapshot"` | `"snapshot"` or `"event_sourced"` (records every state change in `event_store`), for sagas whose `Meta` does not set it: see [event sourcing](../library/state/event-sourcing.md) |
| `event_store` | `SagaEventStore \| str` | `None` | The event store of `"event_sourced"` sagas, or its URL |
| `snapshot_threshold` | `int` | `50` | Default `snapshot_threshold` of event-sourced sagas |
| `storage_layout` | `str` | `"classic"` | `"classic"` (a table per concern; `"legacy"` is accepted) or `"unified"` (every saga on `saga_log`): see [unified saga log](../library/state/unified-saga-log.md) |
| `saga_log` | `SagaLogStore \| str` | `None` | The unified saga log, or its URL |
| `participant` | `str` | `None` | The service name recorded on the unified saga log |
| `publish` | `Publication` | `None` | Events queued with the log write |
| `regions` | `MultiRegionCoordinator` | `None` | Runs steps declared with `region=` on that region's workers: see [multi-region](../library/orchestration/multi-region.md) |
| `replay_config` | `ReplayConfig` | `None` | Snapshots for replay and time travel: see [saga replay](../library/state/saga-replay.md) |
| `snapshot_storage` | `SnapshotStorage` | `None` | Where `replay_config`'s snapshots go: see [snapshot storage](../library/state/snapshot-storage.md) |
| `use_step_statechart` | `bool` | `False` | Run imperative sagas on a step chart: see [step charts](../library/orchestration/step-statechart.md) |

### Parallel failure strategies

Steps with no dependency between them run at the same time. When one of them fails, the
saga is going to compensate; `failure_strategy` decides what happens first to the others
that are still running:

| Strategy | The steps still running | Use it when |
|---|---|---|
| `WAIT_ALL` | Run to their end | A step must never be interrupted halfway |
| `FAIL_FAST` | Are cancelled at once | Steps are safe to interrupt and failing quickly matters |
| `FAIL_FAST_WITH_GRACE` (default) | Get `failure_grace_period` seconds (2 by default) to finish; those still running after it are cancelled | You want a bounded wait |

```python
configure(SagaConfig(failure_strategy="WAIT_ALL"))
```

In every case the saga then fails with the error of the first step of the level that
failed, and compensates the steps that completed.

!!! warning "A cancelled step is not compensated"
    A cancelled step did not complete, so its compensation does not run. If the step was
    interrupted after an external effect (a charge sent, a message published), that effect
    stays. Choose `WAIT_ALL` for sagas with such steps, make the step safe to interrupt, or
    give its compensation `when="started"`, which undoes a step once an attempt ran.

Before 2.6.0, `sagaz.Saga` always waited for every step (`WAIT_ALL`) and ignored this
setting. Set `failure_strategy="WAIT_ALL"` to keep that behaviour.

### SagaConfig environment variables

`SagaConfig.from_env()` reads:

| Variable | Example | Description |
|----------|---------|-------------|
| `SAGAZ_STORAGE_URL` | `postgresql://localhost/db` | Storage connection string |
| `SAGAZ_BROKER_URL` | `kafka://localhost:9092` | Broker connection string |
| `SAGAZ_METRICS` (or `SAGAZ_METRICS_ENABLED`) | `true` / `false` | Enable metrics |
| `SAGAZ_TRACING` (or `SAGAZ_TRACING_ENABLED`) | `true` / `false` | Enable tracing |
| `SAGAZ_LOGGING` (or `SAGAZ_LOGGING_ENABLED`) | `true` / `false` | Enable logging |
| `SAGAZ_STORAGE_TYPE` | `postgresql` / `redis` / `memory` | Storage, when no URL is set |
| `SAGAZ_BROKER_TYPE` | `kafka` / `rabbitmq` / `redis` / `memory` | Broker, when no URL is set |
| `SAGAZ_DEFAULT_TIMEOUT` | `60` | Default step timeout (seconds, > 0) |
| `SAGAZ_DEFAULT_MAX_RETRIES` | `3` | Default retry count (integer, >= 0) |
| `SAGAZ_FAILURE_STRATEGY` | `FAIL_FAST_WITH_GRACE` | `WAIT_ALL`, `FAIL_FAST` or `FAIL_FAST_WITH_GRACE` |
| `SAGAZ_FAILURE_GRACE_PERIOD` | `2` | Grace period of `FAIL_FAST_WITH_GRACE` (seconds, >= 0) |
| `SAGAZ_RETRY_MAX_DELAY` | `30` | Longest wait between a step's attempts (seconds, >= 0) |
| `SAGAZ_COMPENSATION_BACKOFF_BASE` | `0.5` | First wait between a compensation's attempts (seconds, >= 0) |
| `SAGAZ_COMPENSATION_MAX_DELAY` | `30` | Longest wait between a compensation's attempts (seconds, >= 0) |
| `SAGAZ_LISTENER_TIMEOUT` | `5` | Seconds an async listener call may take (> 0) |
| `SAGAZ_RECOVERY_CLAIM_LEASE` | `60` | Seconds a recovery claim holds on the classic storage (> 0) |

Booleans are `true`/`false`, `1`/`0`, `yes`/`no` or `on`/`off`. A value that cannot be
read, such as `SAGAZ_METRICS=maybe` or `SAGAZ_DEFAULT_TIMEOUT=abc`, raises `ValueError`
naming the variable instead of falling back to the default (#730).

### URL schemes

| Scheme | Storage/Broker |
|--------|----------------|
| `postgresql://`, `postgres://` | PostgreSQLSagaStorage |
| `redis://` | RedisSagaStorage / RedisBroker |
| `kafka://` | KafkaBroker |
| `amqp://`, `rabbitmq://` | RabbitMQBroker |
| `memory://` | InMemorySagaStorage / InMemoryBroker |

### Configuration hierarchy

Configuration is resolved in this order (first wins):

1. **Explicit `config=` parameter** passed to Saga constructor
2. **Class-level `listeners`** attribute on Saga subclass
3. **Global configuration** set via `configure(config)`
4. **Default SagaConfig** (in-memory, metrics + logging enabled)

```python
# Priority 1: Explicit config
saga = MySaga(config=explicit_config)

# Priority 2: Class listeners
class MySaga(Saga):
    listeners = [MyCustomListener()]  # These override global config

# Priority 3: Global config
configure(global_config)

# Priority 4: Defaults (automatic)
```

---

## Environment Variables

### Database

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `DATABASE_URL` | PostgreSQL connection string | **Required** | `postgresql://user:pass@host:5432/db` |

`DATABASE_URL` is the database holding the outbox table: the separate outbox database when
you use one, the saga database otherwise. `pg_logical` CDC reads it too unless
`SAGAZ_CDC_DSN` is set. `POSTGRES_URL`, which earlier `sagaz deploy` selfhost and hybrid
files set, still works with a deprecation warning until 3.0; `DATABASE_URL` wins when both
are set.

### Broker

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `BROKER_TYPE` | Broker type | `kafka` | `kafka`, `rabbitmq`, `redis` |
| `KAFKA_BOOTSTRAP_SERVERS` | Kafka brokers | - | `kafka:9092` |
| `RABBITMQ_URL` | RabbitMQ connection | - | `amqp://user:pass@host:5672/` |
| `RABBITMQ_EXCHANGE` | RabbitMQ exchange | `saga-events` | `my-exchange` |
| `REDIS_URL` | Redis connection | - | `redis://redis:6379` |
| `REDIS_STREAM` | Redis stream every event goes to | `sage.outbox` | `orders.outbox` |
| `BROKER_URL` | Used when the broker type's own variable is not set | - | `kafka:9092` |

There is no Kafka topic setting: each event goes to the topic (Kafka) or routing key
(RabbitMQ) named by its `event_type`.

### Worker

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `WORKER_ID` | Unique worker identifier | Auto-generated | `worker-001` |
| `OUTBOX_BATCH_SIZE` | Events per batch | `100` | `500` |
| `OUTBOX_POLL_INTERVAL` | Seconds between polls | `1.0` | `0.5` |
| `OUTBOX_MAX_RETRIES` | Publish attempts before an event is dead-lettered | `10` | `5` |
| `OUTBOX_CLAIM_TIMEOUT` | Seconds before a claimed event is considered stuck | `300` | `120` |
| `OUTBOX_ARCHIVE_DAYS` | Deprecated (#962), ignored: pass `older_than_days=` to `archive_sent_events()` | unset | |
| `SAGAZ_CDC_SWEEP_INTERVAL` / `SAGAZ_CDC_SWEEP_MIN_AGE` | CDC mode sweep (seconds; interval `0` disables it) | `30` / `30` | `60` / `120` |
| `OUTBOX_METRICS_INTERVAL` | Seconds between the health poll's reads of the backlog (outbox lag, DLQ age and depth); `0` disables it | `30` | `15` |

The worker and `OutboxConfig.from_env()` read the same variables (#773). `BATCH_SIZE`,
`POLL_INTERVAL` and `MAX_RETRIES`, the names the worker read before 2.6.1, still work
with a deprecation warning until 3.0.
Booleans read true/false, 1/0, yes/no or on/off, as `SagaConfig.from_env()` does. A value
that cannot be read raises `ValueError` naming the variable, before the worker starts
(#806).

### Snapshot encryption

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `SAGAZ_SNAPSHOT_ENCRYPTION_KEYS` | Keys that encrypt snapshots and replay logs at rest (AES-256-GCM): `<key-id>:<base64 32-byte key>` entries, comma separated; the first encrypts, every one decrypts | unset (no encryption) | `2026-12:<base64>,2026-06:<base64>` |

Every snapshot storage reads it when it is not given `encryption=` (#947), so the saga's
process, workers and the `sagaz replay` CLI share the keys. It needs
`pip install 'sagaz[encryption]'`. See
[Encryption at rest](../library/state/snapshot-storage.md#encryption-at-rest).

### Logging and HTTP

The worker process (`python -m sagaz.core.outbox.worker`) reads:

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` | `INFO` | `DEBUG` |
| `LOG_FORMAT` | `text`, or `json`: one object per line with `timestamp`, `level`, `logger`, `message` (and `exception`) | `text` | `json` |
| `METRICS_PORT` | Port of `/metrics`, `/health/live` and `/health/ready`; `0` serves nothing | `8000` | `9100` |

`/metrics` serves the Prometheus registry (503 without `prometheus-client`).
`/health/live` answers 200 while the worker's event loop runs; `/health/ready` answers 200
while the worker runs and its broker is connected, 503 with the reason otherwise. The
Kubernetes manifests and the Helm chart probe them.

`SAGAZ_LOG_LEVEL`, `SAGAZ_LOG_JSON` (`true` for `json`) and `SAGAZ_METRICS_PORT`, which
earlier `sagaz deploy` files set, still work with a deprecation warning until 3.0.
The worker does no tracing, so it reads no `OTEL_*` variable.

### Optimistic sending

Read where sagas run, not by the worker: a `SagaConfig` with a broker gives its outbox
listener an `OptimisticPublisher` that publishes each event right after its insert
commits, when that process has connected the broker. See
[Optimistic sending](../library/messaging/optimistic-sending.md).

| Variable | Description | Default | Example |
|----------|-------------|---------|---------|
| `OUTBOX_OPTIMISTIC` | Publish right after the commit | `true` | `false` |
| `OUTBOX_OPTIMISTIC_TIMEOUT_MS` | Timeout of that publish (ms); on timeout the worker publishes the event | `500` | `200` |

---

## Kubernetes ConfigMap

Default configuration in `sagaz/deployment/resources/k8s/base/configmap.yaml`:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: outbox-worker-config
  namespace: sagaz
data:
  # Outbox worker (OutboxConfig.from_env, #773)
  OUTBOX_BATCH_SIZE: "100"
  OUTBOX_POLL_INTERVAL: "1.0"
  OUTBOX_MAX_RETRIES: "10"
  # Seconds before a claimed event is considered stuck
  OUTBOX_CLAIM_TIMEOUT: "300"
  # Seconds between the health poll's reads of the backlog (lag and DLQ gauges)
  OUTBOX_METRICS_INTERVAL: "30"

  # Logging: LOG_LEVEL (DEBUG, INFO, WARNING, ERROR, CRITICAL), LOG_FORMAT (text or json)
  LOG_LEVEL: "INFO"
  LOG_FORMAT: "json"

  # Port of /metrics, /health/live and /health/ready (outbox-worker.yaml probes it)
  METRICS_PORT: "8000"
```

`tests/unit/consistency/test_documented_env_vars.py` checks that sagaz reads every
variable of this page, of that ConfigMap and of the Helm chart.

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
    acks="all",                  # Wait for all replicas
    compression_type="gzip",     # Compress messages
    max_batch_size=16384,        # Batch size in bytes
    linger_ms=5,                 # Batch wait time
)
# The topic is not part of the config: each publish names its topic.
```

### Settings every broker shares

`KafkaBrokerConfig`, `RabbitMQBrokerConfig` and `RedisBrokerConfig` extend `BrokerConfig`:

| Setting | Default | Effect |
|---------|---------|--------|
| `connection_timeout_seconds` | `30.0` | Timeout of one connection attempt (RabbitMQ: `connection_timeout`) |
| `publish_timeout_seconds` | `10.0` | Longest one publish may take; a slower one raises `BrokerPublishError`, and the outbox worker retries the event |
| `retry_count` | `3` | Further attempts after a failed `connect()` |
| `retry_backoff_seconds` | `1.0` | Wait before the first retry, doubled before each next one |

`RedisBrokerConfig(ssl=True)` connects with TLS (a `rediss://` URL does too), and
`ssl_cert_reqs` (`required`, `optional`, `none`) says whether the server certificate is
verified.

### RabbitMQBrokerConfig

```python
from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBrokerConfig

config = RabbitMQBrokerConfig(
    url="amqp://user:pass@localhost:5672/",
    exchange_name="saga-events",
    exchange_type="topic",       # topic, direct, fanout
    exchange_durable=True,       # Survive broker restart
)
# Messages are always published as persistent.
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
| `SagaConfig.retry_max_delay`, `compensation_backoff_base`, `compensation_max_delay` | a number >= 0, or `None` |
| `SagaConfig.storage_layout` / `storage_strategy` | `classic`, `unified` / `snapshot`, `event_sourced` |
| `SagaConfig.replay_config` | a `ReplayConfig`; enabling snapshots needs `snapshot_storage` |
| `OutboxConfig.batch_size`, `poll_interval_seconds`, `claim_timeout_seconds` | > 0 |
| `OutboxConfig.max_retries`, `cdc_sweep_min_age_seconds` | >= 0 |
| `OutboxConfig.metrics_poll_interval_seconds` | > 0, or `None` (no health poll) |
| `BrokerConfig.retry_count`, `retry_backoff_seconds` | >= 0; the timeouts > 0 |
| `KafkaBrokerConfig.linger_ms` | an integer >= 0 |
| `RabbitMQBrokerConfig.prefetch_count`, `heartbeat` | an integer >= 0 (0: no limit, no heartbeat) |
| `RedisBrokerConfig.max_stream_length`, `block_timeout_ms` | an integer > 0 |
| `ReplayConfig.retention_days` / `max_snapshots_per_saga` / `compression` | an integer > 0 / an integer > 0 or `None` / `None`, `zstd`, `gzip` (deprecated) |
| `RedisBrokerConfig.ssl_cert_reqs` | `required`, `optional`, `none` |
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

The outbox worker's metrics, their types and labels are in the
[metrics reference](metrics.md#outbox-worker).

---

## Related

- [Kubernetes Deployment](../infrastructure/deployment/kubernetes.md)
- [Benchmarking Guide](../operations/performance/benchmarking.md)
- [Architecture Overview](../architecture/overview.md)
