# Choreography template: Redpanda, a schema registry and partitioned trackers

The FastAPI services of [`local/choreography/`](../choreography/README.md) on Redpanda's
Kafka API, on the topic `sagaz.orders` with four partitions. Every event, the business
ones and the engine's control events, is serialised against its schema in Redpanda's
schema registry (`SCHEMA_REGISTRY_URL`, the Avro schemas of `PAYLOADS` in
`services/checkout.py`). Two trackers share the consumer group `tracker`: the bus keys
each message by correlation id, so a transaction stays on one partition, and the group
gives each partition to one tracker. Both record what they observe on one tracker
log (database `tracker`, `records_events=True`), so either one answers for any
transaction; the demonstration asks both. Orders, inventory and payments each keep their saga
log in a PostgreSQL database of their own (`SAGA_LOG_URL`, ADR-041).

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `redpanda` | `redpandadata/redpanda` | yes | the bus, Kafka API (host port 9092), and the schema registry (host port 8081) |
| `topic` | `redpandadata/redpanda`, once | yes | creates `sagaz.orders` with four partitions |
| `postgres` | `postgres:19-alpine` | yes for this topology | the saga logs: databases `orders`, `inventory` and `payments` (`../choreography/databases.sh`); host port 5433 |
| `orders` | built from `../choreography/Dockerfile` | yes | the initiator, `POST /orders`; host port 8000 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants |
| `tracker-1`, `tracker-2` | built from `../choreography/Dockerfile` | one is enough | trackers in one consumer group (`CONSUMER_NAME`), `GET /transactions/{correlation_id}`; host ports 8001 and 8002 |

**Optional:** more trackers, up to one per partition (more sit idle); Kafka with a
Confluent or Apicurio registry instead of Redpanda.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_redpanda
```

The image installs `sagaz[kafka,postgres,schema-registry]` from PyPI, with FastAPI and
uvicorn; set `SAGAZ_SOURCE` to build another version. The services' code is
`../choreography/services/`, which this template mounts: copy both folders together. The
databases are created with the data volume: after an older version of this template,
start again with `docker compose down -v`. The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what these topologies need, and
[docs/operations/choreography.md](../../../../../docs/operations/choreography.md) how
trackers split the work on each bus.
