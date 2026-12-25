# Architecture overview

This page describes how the Sagaz library is built: the two coordination styles, the
saga log they share, the packages that implement them and the processes a deployment
runs. What each configuration guarantees is in
[Execution guarantees](../reference/execution-guarantees.md).

## System context

Sagaz is a library that runs inside your services. It adds only two kinds of process:

- the ones that move events: the outbox worker or the relay;
- optional tools that read the stores: the tracker, the monitor and the analytics export.

```mermaid
graph TB
    subgraph Services["Your services (sagaz imported)"]
        Orch["Orchestrated saga<br/>sagaz.Saga"]
        Part["Choreography participants<br/>ChoreographedSaga + ChoreographyEngine"]
    end

    subgraph Stores["State and history"]
        SagaStore["Saga storage<br/>(run leases, idempotency keys)"]
        SagaLog["Unified saga log"]
        Outbox["Outbox table"]
    end

    subgraph Transport["Transport"]
        Worker["Outbox worker / relay"]
        Broker["Outbox broker<br/>Kafka, RabbitMQ, Redis Streams"]
        Bus["Choreography bus<br/>Kafka, RabbitMQ, Redis Streams"]
    end

    subgraph Readers["Readers"]
        Tracker["ChoreographyTracker"]
        Monitor["sagaz monitor / CLI"]
        Analytics["Analytics and export"]
    end

    Orch --> SagaStore
    Orch --> SagaLog
    Part --> SagaLog
    Part --> Bus
    SagaLog --> Outbox
    Orch -. OutboxSagaListener .-> Outbox
    Outbox --> Worker
    Worker --> Broker
    Worker --> Bus
    Bus --> Part
    Bus --> Tracker
    SagaLog --> Monitor
    SagaLog --> Analytics
```

## Two coordination styles

- **Orchestration** (`sagaz.Saga`, [ADR-015](adr/adr-015-unified-saga-api.md)). One
  process runs the saga. Steps are direct, in-process calls, not messages
  ([ADR-012](adr/adr-012-synchronous-orchestration-model.md)). The engine orders the
  steps by their dependencies and runs independent steps in parallel. On failure, it
  compensates the completed steps in reverse dependency order. A step can be routed to a
  worker in another region ([ADR-034](adr/adr-034-multi-region-coordination.md)); the
  coordinator still waits for its reply.
- **Choreography** (`sagaz.choreography`, [ADR-029](adr/adr-029-saga-choreography.md)).
  There is no coordinator. Each participant handles events from a bus and emits its own.
  A failure publishes `choreography.compensate`, and every participant undoes its own
  actions in that transaction. A shared blueprint (`Choreography`,
  [ADR-044](adr/adr-044-choreography-blueprint-and-role-scripts.md)) can declare the
  protocol every participant must follow. A tracker derives each transaction's status
  from the events it observes.

## One record: the saga log

Every saga records in the unified saga log
([ADR-041](adr/adr-041-unified-saga-log.md)), on memory, SQLite, PostgreSQL or Redis.
Orchestrated sagas and choreography participants write the same log. An event and its
outbox message are written in one `LogWrite`, and the outbox worker relays the message to
a broker or a bus. The saga storage (`SagaConfig.storage`) keeps no saga state: it holds
run leases and step idempotency keys only.

The supported combinations, which record is authoritative in each, and what commits
atomically are tabled in
[Execution guarantees](../reference/execution-guarantees.md#supported-configurations).

## Package map

| Package | Responsibility |
|---|---|
| `sagaz.core.decorators` | The declarative `sagaz.Saga`: `@action`/`@step`, `@compensate`, `@forward_recovery`, and its execution engine (durability, retries, deadlines, idempotency keys, pivots, resume) |
| `sagaz.core.execution` | The execution graph, the saga and step state charts, pivot analysis, `SagaOrchestrator` |
| `sagaz.core.context` | `SagaContext`: the shared context, with external storage for large values |
| `sagaz.core.config`, `sagaz.core.env` | `SagaConfig` and `configure()`; `.env` and environment loading |
| `sagaz.core.storage` | Saga storage interfaces and backends, `StorageManager`, the event store, the unified saga log, transfer between backends |
| `sagaz.core.outbox` | Outbox events, the worker, brokers, `Publication`, the consumer inbox, the dead letter queue |
| `sagaz.core.listeners`, `sagaz.core.hooks` | Saga listeners (logging, metrics, tracing, outbox) and step hooks |
| `sagaz.core.triggers` | Starting sagas from events: `@trigger`, cron and broker sources |
| `sagaz.core.replay`, `sagaz.core.compliance` | Snapshots, replay and time travel; context encryption, access control and audit for replay |
| `sagaz.core.tenant`, `sagaz.core.regions` | Tenant scoping of every read and write; routing region-assigned steps to regional workers |
| `sagaz.choreography` | Participants, the engine, buses, participant state, the tracker, the relay, the protocol blueprint |
| `sagaz.versioning`, `sagaz.projections` | Saga versions and context migration; read models rebuilt from saga events |
| `sagaz.integrations` | FastAPI, Flask and Django; CDC sources; schema registry; Fluss, Iceberg and Flink SQL export |
| `sagaz.analytics` | The opt-in DuckDB medallion pipeline over saga data |
| `sagaz.observability`, `sagaz.visualization` | Metrics, tracing and logging; Mermaid diagrams; the dashboard server and the Gradio monitor |
| `sagaz.cli` | The `sagaz` command |
| `sagaz.dry_run`, `sagaz.testing` | Validation and simulation without side effects; chaos testing |

[Components](components.md) describes each package and how they call one another.

## Deployment

A deployment needs a database for the stores, a broker or bus if events leave the
process, and outbox workers (or a CDC source) to publish. Which services each
configuration needs, and the templates that run them, are in
[Deployment topologies](../infrastructure/topologies.md); the Kubernetes layout is in
[Kubernetes topology](../infrastructure/k8s-topology.md).

## Design principles

### Transactional boundaries, at-least-once delivery

- An event and the state that produced it share one database transaction only where the
  code writes them together:
  - the saga log's `LogWrite`;
  - your own insert into the outbox, on the connection of your business transaction.

  `OutboxSagaListener` writes its events separately from the saga's state.
- The worker claims outbox rows with `FOR UPDATE SKIP LOCKED` on PostgreSQL, so two
  workers do not publish the same row at the same time. Publication is at least once.
- The consumer inbox deduplicates on the consumer side. With `process_in_transaction`,
  its claim commits with the handler's database writes.
- Effects outside the database need their own idempotency. See
  [Execution guarantees](../reference/execution-guarantees.md#delivery-and-deduplication).

### Failure isolation

- On a failure, completed steps are compensated in reverse dependency order.
- A pivot step marks a point of no return: after it, the saga can only move forward
  ([ADR-023](adr/adr-023-pivot-irreversible-steps.md)).
- Events that keep failing to publish go to the dead letter queue.

### Horizontal scalability

- Outbox workers are stateless and can be scaled independently; `SKIP LOCKED` keeps them
  from contending for the same rows.
- Choreography participants scale as replicas when the replicas share a saga log
  (PostgreSQL or Redis), so any replica can compensate what another did.

### Observability

- Prometheus metrics, structured logging and OpenTelemetry tracing.
- The CLI, the monitor and the analytics pipeline read the saga log.

## Change data capture

The outbox worker can be fed by change data capture instead of polling: PostgreSQL logical
replication or Debezium on Kafka stream the outbox inserts from the write-ahead log
(`sagaz.integrations.cdc`, [ADR-011](adr/adr-011-cdc-support.md)).

```mermaid
graph LR
    PG["PostgreSQL<br/>(WAL stream)"]
    CDC["pg_logical or Debezium"]
    Worker["Outbox worker"]
    Broker["Broker or bus"]

    PG --> CDC
    CDC --> Worker
    Worker --> Broker
```

Measured throughput and lag of polling and CDC are in
[CDC outbox throughput and lag](../operations/performance/cdc-outbox.md).

## Next steps

- [Components](components.md) - The packages and how they interact
- [Data flow](dataflow.md) - How a run, an event and a compensation flow through the system
- [Foundational decisions](decisions.md) - Why we made these choices
- [Unified Saga API (ADR-015)](adr/adr-015-unified-saga-api.md) - One class for declarative and imperative sagas
- [Synchronous Orchestration (ADR-012)](adr/adr-012-synchronous-orchestration-model.md) - Why steps are direct calls, not messages
- [Unified Saga Log (ADR-041)](adr/adr-041-unified-saga-log.md) - One record for both coordination styles
- [Roadmap](../releases/roadmap.md) - Planned features
