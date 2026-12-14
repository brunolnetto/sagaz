# Outbox template

Sagas write the events they publish to `saga_outbox` in PostgreSQL, in the same
transaction as their state. The outbox worker publishes them to the broker and
marks them sent.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `postgres` | `postgres:19-alpine` | yes | saga state and `saga_outbox` (host port 5433) |
| `redis` | `redis:8-alpine` | yes | the broker: Redis Streams, stream `sage.outbox` (host port 6379) |
| `outbox-worker` | built from `Dockerfile` | yes | `python -m sagaz.core.outbox.worker` |

**Optional:** more worker replicas (they claim rows with `SKIP LOCKED`), another
broker (set `BROKER_TYPE` to `kafka` or `rabbitmq` and its URL, and add the
`kafka` or `rabbitmq` extra to `SAGAZ_EXTRAS`), and the
[observability template](../observability/README.md). The worker reads the
variables of `OutboxConfig.from_env` (`OUTBOX_BATCH_SIZE`, `OUTBOX_POLL_INTERVAL`, ...).

## Run it

```bash
docker compose up -d --wait
```

The worker image installs `sagaz[postgres,redis]` from PyPI. Set `SAGAZ_SOURCE` to a
pip requirement URL to build another version, then `docker compose build`.

Point your application at `postgresql://postgres:postgres@localhost:5433/sagaz` and
select the events to publish:

```python
from sagaz import SagaConfig
from sagaz.core.outbox.publication import Publication

config = SagaConfig(
    storage_layout="unified",
    saga_log="postgresql://postgres:postgres@localhost:5433/sagaz",
    publish=Publication({"SagaCompleted": "order.placed", "SagaRolledBack": "order.cancelled"}),
)
```

Stop it with `docker compose down -v`.

## End-to-end check

`scripts/template_e2e/outbox.py` (run by `.github/workflows/deployment-templates.yml`)
runs an order saga that completes and one that compensates against this stack. It
asserts that the worker published `order.placed` and `order.cancelled` to the Redis
stream, with each saga's id, and marked both outbox rows `sent`.
