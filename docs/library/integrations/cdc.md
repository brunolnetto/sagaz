# Change data capture (CDC) for the outbox

This guide shows how to make the outbox worker stream new outbox rows from the database
log instead of polling for them.

By default the outbox worker **polls** `saga_outbox` for pending events. In **CDC
mode**, it receives each inserted row from PostgreSQL's write-ahead log as the
transaction commits, and publishes it at once. Saga code does not change: what writes to
the outbox keeps writing to it. A saga's events are in the same transaction as its state
only with a `Publication` on the [saga log](../state/unified-saga-log.md).
[ADR-011](../../architecture/adr/adr-011-cdc-support.md) explains the design.

## Choose a source

| | `PgLogicalSource` | `DebeziumKafkaSource` |
|---|---|---|
| Reads | PostgreSQL logical replication directly (`pgoutput`) | A Kafka topic written by Debezium's PostgreSQL connector |
| Extra infrastructure | None (`wal_level=logical`, a replication slot) | Kafka, Kafka Connect, Debezium |
| Good fit | PostgreSQL-only deployments | Teams already running Kafka/Kafka Connect, or several consumers of the change stream |
| Setup | Creates its publication and slot on start (`create=True`) | Register the connector: [CDC with Debezium](cdc-debezium.md) |

Both need the `cdc` extra: `pip install 'sagaz[cdc]'` installs `psycopg2-binary`,
`aiokafka` and `httpx`.

Both deliver **at least once**. A batch is acknowledged to the source only after every
event in it was handled: the replication slot's position, or the Kafka offsets.
Consumers deduplicate by `event_id`, for example with the
[consumer inbox](../messaging/consumer-inbox.md).

### Prepare PostgreSQL for `PgLogicalSource`

- Set `wal_level = logical`, which requires a restart. Give the worker at least one
  `max_replication_slots` and one `max_wal_senders`.
- Use a role with `REPLICATION`, or a superuser. Logical decoding is **not filtered by
  row-level security**: the replication role sees every tenant's rows, so treat it as
  privileged. Each event keeps its own `tenant_id`, and the worker publishes it in that
  tenant's scope.
- Watch the slot's disk use. A replication slot retains WAL until it is acknowledged,
  so a stopped worker or a forgotten slot makes the disk grow. Set
  `max_slot_wal_keep_size` and monitor `pg_replication_slots`. Call
  `PgLogicalSource(...).drop_slot()` when you retire a source.

## Run the worker in CDC mode {#running-the-worker-in-cdc-mode}

In code:

```python
from sagaz.core.outbox.worker import OutboxWorker
from sagaz.integrations.cdc import PgLogicalSource

source = PgLogicalSource("postgresql://replicator:...@db/sagas")
worker = OutboxWorker(storage, broker, config, cdc_source=source)
await worker.start()  # streams until worker.stop()
```

With the worker's entry point, `python -m sagaz.core.outbox.worker`, the environment
selects the mode:

| Variable | Default | Meaning |
|---|---|---|
| `SAGAZ_OUTBOX_MODE` | `polling` | `cdc` enables CDC mode |
| `SAGAZ_CDC_SOURCE` | `pg_logical` | `pg_logical` or `debezium` |
| `SAGAZ_CDC_DSN` | `DATABASE_URL` | Replication DSN (`pg_logical`); can use a dedicated role |
| `SAGAZ_CDC_SLOT` / `SAGAZ_CDC_PUBLICATION` | `sagaz_outbox` / `sagaz_outbox_pub` | Slot and publication (`pg_logical`) |
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | Kafka (`debezium`) |
| `SAGAZ_CDC_TOPIC_PREFIX` / `SAGAZ_CDC_GROUP_ID` | `sagaz` / `sagaz-cdc` | Debezium topic prefix and consumer group |
| `SAGAZ_CDC_CONNECT_URL` / `SAGAZ_CDC_CONNECTOR` | unset / `sagaz-outbox` | Kafka Connect REST URL and connector name (`debezium`): when set, the worker polls the connector's status for `sagaz_cdc_connector_status` |
| `SAGAZ_CDC_SWEEP_INTERVAL` | `30` | Seconds between sweeps; `0` disables the sweep |
| `SAGAZ_CDC_SWEEP_MIN_AGE` | `30` | Only events pending longer than this are swept |

### What the sweep catches {#hybrid-recovery-the-sweep}

A streamed event goes through the same path as a polled one: tenant scope, broker,
`SENT` status, retries and the DLQ. A failed publish puts the event back to `PENDING`
with an `UPDATE`. The change stream carries only inserts, so it never delivers that
event again.

So a slow **sweep** claims the events pending longer than `SAGAZ_CDC_SWEEP_MIN_AGE`, and
processes them as polling would. It covers:

- retries after failed publishes;
- rows written before the slot or connector existed, which Debezium's
  `snapshot.mode=no_data` does not read. So switching from polling to CDC needs no
  manual drain;
- anything inserted while the worker was down for longer than the slot keeps WAL.

The sweep leaves fresh events to the stream. An event is published twice only if the
stream lags behind the sweep age, which the at-least-once contract allows.

## Metrics

The worker exports these with its other Prometheus metrics, when `prometheus-client`
is installed. The [metrics reference](../../reference/metrics.md#outbox-worker) lists
them with the outbox worker's.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_cdc_lag_seconds` | histogram | `source` | From the commit of the outbox insert to the end of its processing |
| `sagaz_cdc_events_total` | counter | `source` | Events received from the source and processed |
| `sagaz_cdc_errors_total` | counter | `source`, `kind` | `kind="event"`: an event's processing raised; `kind="mark_sent"`: a batch was published but could not be marked `SENT`, so it stays pending and the sweep publishes it again; `kind="stream"`: the source failed and the worker stopped |
| `sagaz_cdc_connector_status` | gauge | `source`, `connector` | 1 while the source runs, 0 otherwise. `pg_logical` (`connector` is the slot): 1 while the worker consumes the replication stream, 0 once it fails. `debezium` (`connector` is `SAGAZ_CDC_CONNECTOR`): polled from Kafka Connect every `OUTBOX_METRICS_INTERVAL` seconds; 0 when the connector or a task is not `RUNNING` or Kafka Connect cannot be reached |

`sagaz_outbox_failed_events_total` counts the failed publishes, and the sweep retries
them.

`sagaz_cdc_lag_seconds` is observed only when an event is processed. While nothing is
processed, watch `sagaz_outbox_lag_seconds` instead: the age of the oldest pending
event, read from storage, keeps growing.

The outbox Grafana dashboards, for Kubernetes and local, have a **CDC** row: lag
p50/p95/p99, throughput and errors per source. Useful alerts:

```promql
histogram_quantile(0.99, sum(rate(sagaz_cdc_lag_seconds_bucket[5m])) by (le)) > 1
increase(sagaz_cdc_errors_total{kind="stream"}[5m]) > 0
min by (source, connector) (sagaz_cdc_connector_status) == 0   # CDCConnectorDown
```

Also watch the slot itself: lag that the worker cannot see builds up there.

```sql
SELECT slot_name, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)) AS retained
FROM pg_replication_slots;
```

## Performance

On a laptop, CDC kept up with about 7,400 events/s with a lag of milliseconds: a p50 of
8 ms at 1,000 events/s. Polling saturated at about 1,500 events/s, with a lag of
seconds. See [CDC outbox: throughput and lag](../../operations/performance/cdc-outbox.md).

## What the tests verify

- An end-to-end test runs a declarative saga that writes its outbox events to
  PostgreSQL in two tenants. A CDC-mode worker reading `PgLogicalSource` publishes every
  event, with its tenant, **within 200 ms of the commit**
  (`tests/integration/test_cdc_worker_e2e.py`).
- `PgLogicalSource` was tested against a real PostgreSQL 16, including that a
  `REPLICATION NOBYPASSRLS` role receives every tenant's rows. Its `pgoutput` decoder
  was checked against bytes captured from the server.
- `DebeziumKafkaSource` has unit tests over the envelope variants and offset commits.
  Its container test (PostgreSQL, Kafka, Debezium Connect) is in
  `tests/integration/test_cdc_debezium.py`.
