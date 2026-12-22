# Choreography template: RabbitMQ, on the unified saga log

The services of [`local/choreography/`](../choreography/README.md) through a RabbitMQ
topic exchange, `sagaz.orders`. Each participant binds its own queue, so each sees every
event. Participants and tracker share one unified saga log in PostgreSQL
(`SAGA_LOG_URL`, ADR-041): each records what it does there, its events leave through the
log's outbox, and a transaction's status is a row of the log.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `rabbitmq` | `rabbitmq:4.4-management-alpine` | yes | the bus (host ports 5672, 15672) |
| `postgres` | `postgres:19-alpine` | yes for this topology | the unified saga log; host port 5433 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants of `../choreography/services.py` |
| `tracker` | built from `../choreography/Dockerfile` | yes | `ChoreographyTracker(saga_log=...)` |

**Optional:** more replicas of a participant (the same queue).

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_rabbitmq
```

The image installs `sagaz[rabbitmq,postgres]` from PyPI; set `SAGAZ_SOURCE` to build
another version. The services' code is `../choreography/services.py`, which this
template mounts: copy both folders together. The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what this topology needs.
