# CDC with Debezium

This guide shows how to stream outbox rows to the outbox worker through Debezium.
[Change data capture](cdc.md) covers CDC in general and the other source.

Change data capture (CDC) streams outbox rows out of PostgreSQL's write-ahead log (WAL)
as they commit, so the outbox worker does not poll `saga_outbox`. With the Debezium
source:

1. Debezium's PostgreSQL connector runs in Kafka Connect.
2. It writes every `saga_outbox` insert to a Kafka topic.
3. `sagaz.integrations.cdc.debezium.DebeziumKafkaSource` reads that topic.

[ADR-011](../../architecture/adr/adr-011-cdc-support.md) explains the design.

## Choose between CDC and polling

| | Polling (default) | CDC with Debezium |
|---|---|---|
| Latency | Up to the poll interval | Shortly after commit |
| Database load | A claim query every poll, even when idle | The WAL is read once by the replication slot; no queries against `saga_outbox` |
| Moving parts | The worker and PostgreSQL | Also Kafka, Kafka Connect and a replication slot |
| Delivery | At least once | At least once |
| Good fit | Most deployments, low to moderate volume | High event volume, low latency targets, teams already running Kafka |

Stay with polling unless the poll load or latency is a measured problem, or you
already operate Kafka and Kafka Connect. A replication slot is also a new way for the
database to fail: see [Operate it](#operations).

## How it fits together

```mermaid
flowchart LR
    app["Saga / application<br/>INSERT INTO saga_outbox"] --> pg[("PostgreSQL<br/>wal_level=logical")]
    pg -- "pgoutput, slot sagaz_outbox,<br/>publication sagaz_outbox_pub" --> dbz["Debezium PostgreSQL connector<br/>(Kafka Connect)"]
    dbz -- "change events (JSON)" --> topic[["Kafka topic<br/>sagaz.public.saga_outbox"]]
    topic -- "consumer group sagaz-cdc" --> src["DebeziumKafkaSource"]
    src -- "CDCChange batches" --> worker["Outbox worker (CDC mode)"]
    worker -- publish --> broker[["Message broker"]]
    worker -. "ack(position):<br/>commit offsets" .-> src
```

1. The application inserts outbox rows in its own transaction, as with polling.
2. Debezium decodes the WAL through the `pgoutput` plugin and a replication slot. It
   writes one change event per insert to `<topic.prefix>.public.saga_outbox`.
3. `DebeziumKafkaSource` consumes the topic in a consumer group and yields `CDCChange`
   batches.
4. The worker publishes the events and acknowledges each batch, which commits the Kafka
   offsets.

Kafka Connect tracks Debezium's position in the WAL: the slot's confirmed LSN. The
consumer group's committed offsets are the position of the sagaz side.

## Set up Debezium

### Run the local stack {#local-stack-docker-compose}

The CDC template,
[`sagaz/deployment/resources/local/cdc/`](https://github.com/brunolnetto/sagaz/blob/develop/sagaz/deployment/resources/local/cdc/README.md),
runs the whole pipeline in Docker Compose. It is the only compose stack with Debezium,
and the CI job `cdc` runs an order saga against it.

```bash
cd sagaz/deployment/resources/local/cdc
docker compose up -d --wait
curl -s localhost:8083/connectors/sagaz-outbox/status
```

| Service | Purpose |
|---|---|
| `postgres` | Saga state and `saga_outbox`, `wal_level=logical` (required for logical decoding) |
| `kafka` | Single-node KRaft broker: the change topic and the published events (`localhost:9092`) |
| `connect` | Kafka Connect with the Debezium connectors, REST API on `localhost:8083` |
| `register-connector` | One-shot: creates `saga_outbox` and the change topic, registers the outbox connector and waits until it streams |
| `outbox-worker` | `SAGAZ_OUTBOX_MODE=cdc`, `SAGAZ_CDC_SOURCE=debezium`: reads the change topic, publishes each event and marks it sent |

PostgreSQL listens on host port 5433.

The connector creates its publication for `public.saga_outbox`, so the table must exist
before the connector is registered. `register-connector` therefore initializes the
outbox storage first, with `PostgreSQLOutboxStorage.initialize()`.

The repository's root `docker-compose.yaml` runs PostgreSQL with `wal_level=logical`
too. That is enough for the [`pg_logical` source](cdc.md), without Kafka Connect.

### Configure the connector

The configuration ships with sagaz at
`sagaz/deployment/resources/local/postgres/debezium/saga-outbox-connector.json`:

| Setting | Value | Why |
|---|---|---|
| `plugin.name` | `pgoutput` | Built into PostgreSQL 10+, no server extension needed |
| `table.include.list` | `public.saga_outbox` | Only the outbox is captured |
| `publication.name` / `publication.autocreate.mode` | `sagaz_outbox_pub` / `filtered` | Debezium creates a publication for the included table only |
| `slot.name` | `sagaz_outbox` | One slot per connector; must be unique per database |
| `topic.prefix` | `sagaz` | Topic `sagaz.public.saga_outbox` |
| `snapshot.mode` | `no_data` | Stream from the slot's creation, without re-reading existing rows (see below) |
| `skipped.operations` | `u,d,t` | Status updates, archiving deletes and truncates are not events |
| `tombstones.on.delete` | `false` | No tombstones for deleted rows |
| `heartbeat.interval.ms` | `10000` | Lets the slot advance while the outbox is idle (see [Operations](#operations)) |
| `key.converter`, `value.converter` | `JsonConverter`, `schemas.enable=false` | Schemaless JSON; the source accepts both forms |
| `database.initial.statements` | `SELECT set_config('app.tenant_id', '*', false)` | Lets snapshot queries see every tenant under row-level security (see [Multi-tenancy](#multi-tenancy)) |

With `snapshot.mode=no_data`, rows committed before the slot existed are not captured.
Switch the worker to CDC only after the connector is running. The CDC worker's
[sweep](cdc.md#hybrid-recovery-the-sweep) publishes what is already pending, so no
separate drain is needed. With the sweep turned off (`SAGAZ_CDC_SWEEP_INTERVAL=0`), let a
polling worker drain the pending events before you switch.

With `snapshot.mode=initial` instead, the source skips snapshot reads (`op = r`) of rows
that are no longer `pending`. So events already published are not sent again.

### Register the connector from Python

`sagaz.integrations.cdc.debezium_connect` loads the shipped config and applies your
overrides. It creates or updates the connector with `PUT /connectors/<name>/config`,
which is idempotent:

```python
from sagaz.integrations.cdc.debezium_connect import (
    outbox_connector_config,
    register_connector,
    wait_until_running,
)

config = outbox_connector_config(
    {
        "database.hostname": "db.internal",
        "database.user": "sagaz_cdc",
        "database.password": password,
        "database.dbname": "orders",
        "topic.prefix": "orders",
        "slot.name": "orders_outbox",
    }
)
await register_connector("http://connect:8083", config)  # name defaults to "sagaz-outbox"
status = await wait_until_running("http://connect:8083", timeout=60)
```

`wait_until_running()` polls `GET /connectors/<name>/status` until the connector and
all its tasks are `RUNNING`, and returns that status. Right after registration, Kafka
Connect may answer 404 because it has no status yet: `wait_until_running()` waits
through that. After `timeout` seconds, it raises `CDCError` with the last status.
`connector_status()` reads the status once, and `is_running()` checks one.

Overrides are converted to strings, so `True` becomes `"true"`. `None` removes a key.
Errors raise `CDCError`, for example when Connect is unreachable or rejects the
configuration.

In production, keep secrets out of the JSON: use a Kafka Connect config provider in the
password value, such as `${file:...}` or `${env:...}`.

## Read the topic with `DebeziumKafkaSource`

```python
from sagaz.integrations.cdc.debezium import DebeziumKafkaSource

source = DebeziumKafkaSource(
    "kafka:9092",                # bootstrap servers (str or list)
    topic_prefix="sagaz",        # the connector's topic.prefix
    group_id="sagaz-cdc",        # consumer group = sagaz's position
    max_batch_size=100,          # at most N records per batch...
    max_wait_ms=500,             # ...or whatever arrived within T ms
    consumer_options={           # passed to aiokafka.AIOKafkaConsumer
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": "SCRAM-SHA-512",
        "sasl_plain_username": "sagaz",
        "sasl_plain_password": secret,
    },
)

await source.start()
async for batch in source.changes():
    for change in batch:
        await publish(change.event)       # change.event is an OutboxEvent
    await source.ack(batch[-1].position)  # commits the offsets
await source.stop()
```

It implements the `CDCSource` protocol: `name = "debezium"`, `start`, `stop`, `changes`
and `ack`. Install it with `pip install 'sagaz[cdc]'`, which brings aiokafka and httpx.

| Argument | Default | Meaning |
|---|---|---|
| `bootstrap_servers` | `localhost:9092` | Kafka brokers |
| `topic_prefix` | `sagaz` | Builds the topic `<prefix>.public.saga_outbox` |
| `topic` | | Overrides the topic name entirely |
| `group_id` | `sagaz-cdc` | Consumer group; every worker of one deployment shares it |
| `max_batch_size` / `max_wait_ms` | `100` / `500` | `getmany` limits per batch |
| `auto_offset_reset` | `earliest` | Where a new group starts, so nothing captured before the first start is missed |
| `consumer_options` | | Extra `AIOKafkaConsumer` arguments (TLS, SASL, client id, ...); `enable_auto_commit` is always forced off |
| `consumer_factory` | aiokafka | `factory(topic, **config)` returning a consumer; for tests |

### What becomes a change

Each Kafka record value is a Debezium change event, with or without the
`{"schema": ..., "payload": ...}` wrapper:

| Record | Result |
|---|---|
| `op = c` (insert) | A `CDCChange` |
| `op = r` (snapshot read) of a `pending` row | A `CDCChange` |
| `op = r` of a row already `sent`, `claimed` or `dead_letter` | Skipped |
| `op = u`, `d`, `t`, `m` | Skipped |
| Tombstone (null value) | Skipped |
| Not JSON, not a change event, or a row that cannot be mapped | Counted as failed, logged, skipped |

`event_from_row` maps the `after` row. `jsonb` columns arrive as JSON strings,
`timestamptz` as ISO-8601 strings (`ZonedTimestamp`), and `uuid` as strings.
`CDCChange.committed_at` is the commit time from `source.ts_ms`, else the event's
`ts_ms`. It measures the lag.

`source.stats` counts `received`, `changes`, `skipped` and `failed` records. A record
that is skipped or fails never stops the stream. Its offset is committed with the next
acknowledged batch, or at once if no batch is waiting for an acknowledgement.

The source expects Debezium's default envelope. Do not add the
`ExtractNewRecordState` or `EventRouter` transforms to this connector: the
outbox worker, not Debezium, routes events to their destinations.

## Know the delivery guarantees

`CDCChange.position` maps each Kafka partition to the offset of the last record
handled. The position of a batch's last change covers the whole batch, including
skipped records after it. `ack(position)` commits `offset + 1` for each of those
partitions. Offsets are never committed automatically, so:

- A batch is acknowledged only after the worker has published it.
- If the worker stops or crashes before acknowledging, the next consumer of the group
  consumes the batch again, after a restart or a rebalance.
- Debezium itself delivers at least once: after a connector restart it may
  re-send changes from the last flushed LSN.

Delivery is therefore **at least once**, as with polling, and consumers must be
idempotent. Every event carries its `event_id`, so use the
[consumer inbox](../messaging/consumer-inbox.md) to deduplicate on the consumer
side.

Ordering is per Kafka partition. Debezium keys each record by the row's primary key,
`event_id`. So with more than one partition, events are ordered only per event. If the
worker relies on commit order, keep the topic at one partition. When Kafka creates the
topic, the broker's `num.partitions` sets it; the compose stack uses 1.

## Run it with several tenants {#multi-tenancy}

`tenant_id` is an ordinary column of `saga_outbox`. So it travels in the change event
and ends up in `OutboxEvent.tenant_id`. The worker sees every tenant's events, like the
polling worker in the system scope.

Row-level security and Debezium:

- **Streaming is not filtered by row-level security.** Logical decoding reads changes
  from the WAL. The query rewriter applies row-level security policies to SQL
  statements, and decoding the WAL runs no query against `saga_outbox`. PostgreSQL
  checks the replication role's privileges once, when the replication connection
  starts, not for each change. Every committed insert of every tenant is streamed.
- **Snapshots are queries, and are filtered.** With a snapshot mode that reads data,
  Debezium runs `SELECT` on `saga_outbox` over a regular connection. `saga_outbox` uses
  `FORCE ROW LEVEL SECURITY`, so even the table owner sees only the rows the policy
  admits. Without a tenant setting, the policy admits only the `default` tenant. The
  shipped config sets `app.tenant_id = '*'`, the system scope, through
  `database.initial.statements`, so snapshot queries see every tenant. A role with
  `BYPASSRLS`, or a superuser, works too.
- **Why the system scope.** PostgreSQL's documentation notes a case for a replication
  role with neither `SUPERUSER` nor `BYPASSRLS`: the publisher's row security policies
  can run during the initial table copy of a subscription. It suggests
  `options=-crow_security=off` for roles that do not trust table owners. With that
  setting, a table protected by row-level security halts the copy instead. Debezium's
  snapshot follows the same rule.

The connector's role needs:

- `REPLICATION` and `LOGIN`;
- `SELECT` on `saga_outbox`, for snapshots;
- with `publication.autocreate.mode=filtered`, ownership of `saga_outbox` and `CREATE`
  on the database. PostgreSQL requires the owner to add a table to a publication.

To avoid granting ownership, create the publication once as the owner and set
`publication.autocreate.mode=disabled`:

```sql
CREATE PUBLICATION sagaz_outbox_pub FOR TABLE public.saga_outbox;
```

## Operate it {#operations}

**Replication slot and WAL retention.** The slot keeps every WAL segment from its
confirmed LSN onwards. If Kafka Connect or the connector is down, WAL piles up on the
database's disk until it comes back. With no limit, PostgreSQL eventually runs out of
disk. To prevent it:

- Set `max_slot_wal_keep_size` (PostgreSQL 13+), so an abandoned slot is invalidated
  instead of filling the disk. You must then re-create the connector. The worker's sweep
  publishes the rows still pending.
- Drop the slot when you retire CDC:
  `SELECT pg_drop_replication_slot('sagaz_outbox');`.
- Keep `heartbeat.interval.ms` on. The database may have much more traffic in other
  tables than in `saga_outbox`. Then also set `heartbeat.action.query` to an update of a
  small heartbeat table in the publication. The slot's LSN then advances even when no
  outbox rows are written.

**Monitoring.**

- Slot lag on the database:
  ```sql
  SELECT slot_name, active,
         pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)) AS lag
  FROM pg_replication_slots WHERE slot_name = 'sagaz_outbox';
  ```
  Alert when `active` is false or the lag keeps growing.
- Connector health: `GET /connectors/sagaz-outbox/status`, or `connector_status()`. A
  `FAILED` task needs a restart:
  `POST /connectors/sagaz-outbox/restart?includeTasks=true`.
- Consumer lag of the `sagaz-cdc` group on `sagaz.public.saga_outbox`:
  `kafka-consumer-groups.sh --describe --group sagaz-cdc`.
- `DebeziumKafkaSource.stats.failed`: records the source could not decode.
- Debezium's JMX metrics (`MilliSecondsBehindSource`, `QueueRemainingCapacity`).

**Failover.** A logical slot lives on the primary. Before PostgreSQL 17, a promoted
standby does not have it. On 17 and later, use failover slots: `failover = true` and
`sync_replication_slots`. After a failover without the slot, re-create the connector.
The worker's sweep publishes the rows still pending from the gap.

## Run the CDC worker

Run the outbox worker with `SAGAZ_OUTBOX_MODE=cdc` and `SAGAZ_CDC_SOURCE=debezium`, plus
`KAFKA_BOOTSTRAP_SERVERS`, `SAGAZ_CDC_TOPIC_PREFIX` and `SAGAZ_CDC_GROUP_ID`. Or pass
`cdc_source=DebeziumKafkaSource(...)` to `OutboxWorker`. The connector's
`snapshot.mode=no_data` skips rows that already existed. The worker's sweep publishes
those, and retries failed publishes. See
[Run the worker in CDC mode](cdc.md#running-the-worker-in-cdc-mode).

## Metrics

[CDC metrics](cdc.md#metrics) describes `sagaz_cdc_lag_seconds`,
`sagaz_cdc_events_total` and `sagaz_cdc_errors_total`, here with `source="debezium"`.
Debezium's own connector metrics, above, complement them.
