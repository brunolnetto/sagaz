# CDC template

Change data capture of the outbox (ADR-011): Debezium reads the inserts into
`saga_outbox` from PostgreSQL's write-ahead log and writes them to the Kafka topic
`sagaz.public.saga_outbox`. The outbox worker in CDC mode reads that topic,
publishes each event to Kafka under its event type and marks it sent. Nothing polls
the table.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `postgres` | `postgres:19-alpine`, `wal_level=logical` | yes | saga state and `saga_outbox` (host port 5433) |
| `kafka` | `confluentinc/cp-kafka:8.4.1`, KRaft | yes | change topic and broker (host port 9092) |
| `connect` | `quay.io/debezium/connect:3.7.1.Final` | yes | Kafka Connect with the Debezium PostgreSQL connector (port 8083) |
| `register-connector` | built from `Dockerfile` | yes, once | creates `saga_outbox` and the change topic, registers the connector, waits until it streams |
| `outbox-worker` | built from `Dockerfile` | yes | `python -m sagaz.core.outbox.worker` with `SAGAZ_OUTBOX_MODE=cdc`, `SAGAZ_CDC_SOURCE=debezium` |

`register-connector` registers the connector configuration that ships in
[`../postgres/debezium/saga-outbox-connector.json`](../postgres/debezium/saga-outbox-connector.json),
mounted from there: copy that file along if you copy this directory.

**Optional:** another broker for the published events (the worker's `BROKER_TYPE`),
a schema registry, the [observability template](../observability/README.md). Without
Kafka Connect, the worker can read PostgreSQL's logical replication directly
(`SAGAZ_CDC_SOURCE=pg_logical`, see `docs/library/integrations/cdc.md`): then `connect` and
`register-connector` are not needed.

## Run it

```bash
docker compose up -d --wait
```

The image installs `sagaz[postgres,kafka,cdc]` from PyPI. Set `SAGAZ_SOURCE` to a
pip requirement URL to build another version, then `docker compose build`.

Point your application's unified saga log (or its outbox storage) at
`postgresql://postgres:postgres@localhost:5433/sagaz`, as in the
[outbox template](../outbox/README.md). Stop it with `docker compose down -v`.

## End-to-end check

`scripts/template_e2e/cdc.py` (run by `.github/workflows/deployment-templates.yml`)
runs an order saga that completes and one that compensates against this stack. It
asserts that the worker marked both outbox rows `sent` and that Kafka holds one
message per saga, on `order.placed` and on `order.cancelled`.
