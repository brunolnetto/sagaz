# CDC template: PostgreSQL logical replication

Sagas write the events they publish to `saga_outbox` in PostgreSQL. Nobody polls the
table: the outbox worker reads PostgreSQL's write-ahead log through logical replication
(the built-in `pgoutput` plugin), publishes each inserted row to the broker, and marks it
sent. No Debezium and no Kafka: compare with [`local/cdc/`](../cdc/README.md).

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `postgres` | `postgres:19-alpine`, `wal_level=logical` | yes | saga state and `saga_outbox` (host port 5433) |
| `redis` | `redis:8-alpine` | yes | the broker: Redis Streams, stream `sage.outbox` (host port 6379) |
| `outbox-worker` | built from `../outbox/Dockerfile` | yes | `python -m sagaz.core.outbox.worker` with `SAGAZ_OUTBOX_MODE=cdc`, `SAGAZ_CDC_SOURCE=pg_logical` |

**One worker only:** a replication slot has one consumer. The worker creates the
publication (`SAGAZ_CDC_PUBLICATION`) and the slot (`SAGAZ_CDC_SLOT`) when they are
missing, which needs a role with `REPLICATION` that owns `saga_outbox` (the template
uses the superuser). **An abandoned slot keeps WAL forever:** drop it
(`SELECT pg_drop_replication_slot('sagaz_outbox')`) when you remove the worker.

**Optional:** another broker (`BROKER_TYPE` and its URL, and its extra in
`SAGAZ_EXTRAS`), and the polling sweep for rows CDC missed
(`SAGAZ_CDC_SWEEP_INTERVAL`).

## Run it

```bash
docker compose up -d --wait
sagaz demo run cdc_pg_logical
```

The worker image installs `sagaz[postgres,redis,cdc]` from PyPI. Set `SAGAZ_SOURCE` to
a pip requirement URL to build another version, then `docker compose build`. The
topology reference, [docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what this topology needs.
