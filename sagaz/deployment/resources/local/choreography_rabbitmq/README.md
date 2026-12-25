# Choreography template: RabbitMQ, a unified saga log per service

The FastAPI services of [`local/choreography/`](../choreography/README.md) through a
RabbitMQ topic exchange, `sagaz.orders`. Each service binds its own queue, so each sees
every event. Each service records what it does on its own unified saga log in PostgreSQL
(`SAGA_LOG_URL`, ADR-041), a database per service, and its events leave through that
log's outbox.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `rabbitmq` | `rabbitmq:4.4-management-alpine` | yes | the bus (host ports 5672, 15672) |
| `postgres` | `postgres:19-alpine` | yes for this topology | the saga logs: databases `orders`, `inventory` and `payments` (`../choreography/databases.sh`); host port 5433 |
| `orders` | built from `../choreography/Dockerfile` | yes | the initiator, `POST /orders`; host port 8000 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants |
| `tracker` | built from `../choreography/Dockerfile` | yes | `GET /transactions/{correlation_id}`, statuses on its own saga log (database `tracker`); host port 8001 |

**Optional:** more replicas of a service (the same queue, the same database).

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_rabbitmq
```

The image installs `sagaz[rabbitmq,postgres]` from PyPI, with FastAPI and uvicorn; set
`SAGAZ_SOURCE` to build another version. The services' code is
`../choreography/services/`, which this template mounts: copy both folders together. The
databases are created with the data volume: after an older version of this template,
start again with `docker compose down -v`. The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what this topology needs.
