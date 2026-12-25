# Formations

A **formation** is a set of roles wired together to run sagas. This page describes them
without naming products: each role has a few kinds, and a formation picks one kind per
role, within the rules below. [Deployment topologies](topologies.md) then says which
services fill each role, and which template runs it; [Execution
guarantees](../reference/execution-guarantees.md#supported-configurations) says what each
supported configuration guarantees.

## Roles

```mermaid
flowchart LR
    App[Application process] -->|writes state| Store[(Store)]
    Store -->|committed messages| Relay[Relay]
    Relay --> Transport{{Transport}}
    Transport --> Consumers[Participants, trackers,<br/>regional workers, consumers]
    Store -->|history| Projection[Projection]
    App -.-> Telemetry[Telemetry]
    App -.-> Monitor[Monitor]
```

| Role | What it does | Kinds | In sagaz |
|---|---|---|---|
| Application process | runs the sagas; sagaz is a library inside it | one process, or many replicas | your process |
| Coordination | decides which step runs next | central (orchestration), or each participant reacts to events (choreography) | `sagaz.Saga`; `ChoreographyEngine` |
| Layout | how state and history are written | separate state and optional history (classic), or one append-only log (unified) | `storage=`; `storage_layout="unified"`, `saga_log=` |
| Store | holds the authoritative state | in process; a local file; a shared relational database; a shared key-value store | memory, SQLite, PostgreSQL, Redis |
| Relay | moves messages committed with the state out of the store | none; a worker that polls an outbox table; a reader of the database's change log, built in or through a connector | the outbox worker, `SAGAZ_OUTBOX_MODE=polling` or `cdc` with `pg_logical` or `debezium` |
| Transport | carries messages between processes | in process; a stream; a partitioned log; a message queue with exchanges | memory, Redis Streams, Kafka, RabbitMQ: as an outbox **broker** (what the relay publishes to) or a choreography **bus** (what participants subscribe to) |
| Schema contract | checks message payloads against a shared schema | none, or a registry | `SchemaRegistrySerializer` |
| Observer | follows choreographed sagas and acts on deadlines | none; one tracker; one tracker per partition | `ChoreographyTracker`, `PartitionedTrackers` |
| Placement | where a step runs | one region, or steps sent to regional workers | `MultiRegionCoordinator`, `RegionalWorker` |
| Isolation | separates tenants that share the services | none; tenant scoping in the application; scoping enforced by the database | `TenantRegistry`; PostgreSQL row-level security |
| Projection | a read-only copy of the history for analysis | none; embedded queries; a streaming table tiered to a lake table | `SagaAnalyticsPipeline` (DuckDB); `sagaz analytics export` (Fluss, Iceberg) |
| Telemetry | metrics, logs, traces, alerts | none, or any subset | Prometheus, Loki, an OTLP receiver, Alertmanager |
| Monitor | shows runs live or from the saga log | none; web; Gradio | `sagaz monitor` |

## Rules

These rules decide which combinations form. Each is enforced by sagaz or follows from
what the role needs.

1. **More than one process needs a shared store.** An in-process store or a local file
   holds sagas for one process. Replicas, a separate relay and a tracker that reads the
   log need the relational database (or, in the classic layout, the key-value store).
2. **The unified log needs a relational or embedded store.** It runs on memory, SQLite or
   PostgreSQL; a Redis saga log is refused.
3. **A message is atomic with the state only through the unified log.** A `Publication`
   queues it in the same write; the classic layout refuses a `Publication`, and its
   `OutboxSagaListener` publishes after the state is written, not atomically with it.
4. **A relay that runs as its own process reads a shared relational database.** The
   worker process (`python -m sagaz.core.outbox.worker`) reads PostgreSQL. A worker inside
   your process can read any outbox storage.
5. **Reading the change log needs a database that exposes one.** CDC needs PostgreSQL with
   `wal_level=logical`. The built-in reader holds one replication slot, so it has one
   consumer; the connector route also needs Kafka and Kafka Connect.
6. **Choreography needs a transport that every participant reaches.** In process for one
   process; otherwise a stream, a partitioned log or a queue. In the unified layout the
   log's outbox is relayed to the bus (`EventBusBroker`).
7. **Partitioned observers need a partitioned transport.** One tracker per partition of a
   consumer group, as on Kafka-compatible logs.
8. **Placement needs a transport each region reaches**: one shared bus, or one per region.
   Regions place the steps of orchestrated sagas.
9. **Database-enforced isolation needs the relational database**, and an ordinary role:
   a superuser or a `BYPASSRLS` role skips it.
10. **The lake projection reads the unified log.** It reads by cursor from any saga log,
    or through the change log from a PostgreSQL one (`--cdc`); it is a projection, never
    the authority.
11. **Telemetry, monitors and projections are overlays.** They read from a formation; they
    do not change what it guarantees.

## Formations

The base formations differ in coordination, store and relay; the overlays (isolation,
placement, projection, telemetry, monitor) add to any base that satisfies their rule.

### Orchestrated

| Formation | Store | Relay | Transport | Processes | Local template |
|---|---|---|---|---|---|
| O1. Embedded | in process or local file | none | none | one | none needed |
| O2. Shared state | relational, or key-value (classic) | none | none | many replicas | `local/postgres/` |
| O3. Shared state with events after the fact | as O2, classic | none: `OutboxSagaListener` | a broker | many | none (the presets run O4) |
| O4. Transactional outbox, polling | relational, unified | a polling worker, one or more replicas | a broker | many | `local/outbox/` (stream); presets `local/redis/`, `local/kafka/`, `local/rabbitmq/` |
| O5. Transactional outbox, built-in change log | relational with a change log, unified | one change-log reader, with an optional polling sweep | a broker | many | `local/cdc_pg_logical/` |
| O6. Transactional outbox, change-log connector | as O5 | the connector (on a partitioned log) and a worker | a broker | many | `local/cdc/` |

### Choreographed

| Formation | Participant state | History | Transport | Observer | Local template |
|---|---|---|---|---|---|
| C1. In process | in process | in process | in process | optional | none needed |
| C2. Distributed, state in memory | in process, per participant | none | a stream, log or queue | one tracker | `local/choreography/` without `SAGA_LOG_URL` |
| C3. Distributed, shared state | relational, shared by replicas | none | as C2 | one tracker | `local/choreography_kafka/` |
| C4. Distributed, unified log | in the log | relational or key-value, unified | the log's outbox relayed to the bus | one tracker | `local/choreography_rabbitmq/`, `local/choreography/` (Redis) |
| C5. Partitioned, with a schema contract | in the log | relational, unified | a partitioned log with a registry, fed by the log's outbox | one tracker per partition | `local/choreography_redpanda/` |

In the choreography templates (`local/choreography/` and its siblings) each service is a
FastAPI app in its own container with a store of its own (a PostgreSQL database or a Redis
database per service), shared only by its replicas; the services share the transport and
nothing else. The tracker is a service too, with a saga log of its own where it records the
events it observes (`records_events=True`), so its statuses survive a restart.

### Overlays

| Overlay | Applies to | Local template |
|---|---|---|
| Placement across regions | orchestrated bases, with a transport per rule 8 | `local/multi_region/` |
| Tenant isolation | any base; enforced by the database on a relational store | none |
| Embedded projection | any base: reads the storage or the saga log | none |
| Lake projection | bases with a unified log | `local/lakehouse/` |
| Telemetry | any base | `local/observability/` |
| Monitor | any base | none |

## Choosing

Start from the smallest formation that meets the need, and move one step at a time:

- one process, no messages to other systems: O1 or C1;
- replicas, but other systems do not consume your events: O2 or C3;
- other systems consume your events and must never miss one: O4. Move to O5 when the
  database's change log is available and polling latency or load matters, or to O6 when a
  connector platform already runs;
- independent services that own their steps: C2 to C5, adding shared state, the unified
  log, partitions and a schema contract as the number of participants and replicas grows.

Add overlays as they become necessary; each one names the services it needs in
[Deployment topologies](topologies.md).

## Keeping this current

`tests/unit/docs/test_deployment_topologies.py` checks that every path this page names
exists, and that every template under `local/` appears on it.
