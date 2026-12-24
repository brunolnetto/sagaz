# Choreography template: Redpanda, a schema registry and partitioned trackers

The services of [`local/choreography/`](../choreography/README.md) on Redpanda's Kafka
API, on the topic `sagaz.orders` with four partitions. Every event, the business ones and
the engine's control events, is serialised against its schema in Redpanda's schema
registry (`SCHEMA_REGISTRY_URL`, the Avro schemas of `PAYLOADS` in `services.py`). Two
trackers share the consumer group `tracker`: the bus keys each message by correlation id,
so a transaction stays on one partition, and the group gives each partition to one
tracker. Participants and trackers share one saga log in PostgreSQL (`SAGA_LOG_URL`,
ADR-041): each transaction's status is a row of the log.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `redpanda` | `redpandadata/redpanda` | yes | the bus, Kafka API (host port 9092), and the schema registry (host port 8081) |
| `topic` | `redpandadata/redpanda`, once | yes | creates `sagaz.orders` with four partitions |
| `postgres` | `postgres:19-alpine` | yes for this topology | the saga log (`SAGA_LOG_URL`): participant state and the trackers' statuses; host port 5433 |
| `inventory`, `payments` | built from `../choreography/Dockerfile` | yes | the participants of `../choreography/services.py` |
| `tracker-1`, `tracker-2` | built from `../choreography/Dockerfile` | one is enough | `ChoreographyTracker`s in one consumer group (`CONSUMER_NAME`) |

**Optional:** more trackers, up to one per partition (more sit idle); Kafka with a
Confluent or Apicurio registry instead of Redpanda.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_redpanda
```

The image installs `sagaz[kafka,postgres,schema-registry]` from PyPI; set
`SAGAZ_SOURCE` to build another version. The services' code is
`../choreography/services.py`, which this template mounts: copy both folders together.
The topology reference,
[docs/infrastructure/topologies.md](../../../../../docs/infrastructure/topologies.md),
lists what these topologies need, and
[docs/operations/choreography.md](../../../../../docs/operations/choreography.md) how
trackers split the work on each bus.
