# Choreography template: Kafka, a database per service

The FastAPI services of [`local/choreography/`](../choreography/README.md) on a Kafka
topic, `sagaz.orders`. Each service has its own consumer group, so each sees every event.
Each keeps its state (the actions it may undo, the deliveries it handled) on a saga log of
its own, a PostgreSQL database per service that only its replicas share.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `kafka` | `confluentinc/cp-kafka:8.4.1` | yes | the bus (host port 9092) |
| `postgres` | `postgres:19-alpine` | yes for this topology | the saga logs: databases `orders`, `inventory` and `payments` (`../choreography/databases.sh`); host port 5433 |
| `orders` | built from `../choreography/Dockerfile` | yes | the initiator, `POST /orders`; host port 8000 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants |
| `tracker` | built from `../choreography/Dockerfile` | yes | `GET /transactions/{correlation_id}`, statuses on its own saga log (database `tracker`); host port 8001 |

**Optional:** a schema registry for the events; more replicas of a service (same
consumer group, the same database). Without `SAGA_LOG_URL` a service keeps its state in
memory, and a restart forgets what it would have to undo.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_kafka
```

The image installs `sagaz[kafka,postgres]` from PyPI, with FastAPI and uvicorn; set
`SAGAZ_SOURCE` to build another version. The services' code is
`../choreography/services/`, which this template mounts: copy both folders together. The
databases are created with the data volume: after an older version of this template,
start again with `docker compose down -v`. The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what this topology needs.
