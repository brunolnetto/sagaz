# Choreography template: Kafka, state in PostgreSQL

The services of [`local/choreography/`](../choreography/README.md) on a Kafka topic,
`sagaz.orders`. Each participant has its own consumer group, so each sees every event.
Each keeps its participant state in PostgreSQL (the actions it may undo, the deliveries
it handled), which its replicas share, and the tracker saves each transaction's status
there.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `kafka` | `confluentinc/cp-kafka:8.4.1` | yes | the bus (host port 9092) |
| `postgres` | `postgres:19-alpine` | yes for this topology | participant state (`STATE_URL`) and the tracker's records (`TRACKER_STORAGE_URL`); host port 5433 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants of `../choreography/services.py` |
| `tracker` | built from `../choreography/Dockerfile` | yes | `ChoreographyTracker`, its records in PostgreSQL |

**Optional:** a schema registry for the events; more replicas of a participant (same
consumer group, the same state). Without `STATE_URL` a participant keeps its state in
memory, and a restart forgets what it would have to undo.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_kafka
```

The image installs `sagaz[kafka,postgres]` from PyPI; set `SAGAZ_SOURCE` to build
another version. The services' code is `../choreography/services.py`, which this
template mounts: copy both folders together. The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what this topology needs.
