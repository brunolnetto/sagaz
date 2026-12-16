# Components

This page describes the packages of the `sagaz` library, what each is responsible for,
and how they call one another. The public names are re-exported from `sagaz` and from each
package's `__init__`; the modules whose name starts with `_` are internal.

## Package layout

```text
sagaz/
├── __init__.py          # the public API: Saga, action, compensate, SagaConfig, ...
├── core/
│   ├── decorators/      # the declarative sagaz.Saga and its execution engine
│   ├── saga/            # the deprecated imperative Saga (sagaz.core.saga.Saga)
│   ├── execution/       # execution graph, state charts, pivots, SagaOrchestrator
│   ├── context/         # SagaContext
│   ├── config/          # SagaConfig, configure()
│   ├── env/             # .env and environment variables
│   ├── types/           # SagaStatus, SagaStepStatus, SagaResult, ...
│   ├── exceptions/      # the exception hierarchy
│   ├── strategies/      # failure strategies of parallel steps
│   ├── storage/         # saga storage, StorageManager, event store, saga log, transfer
│   ├── outbox/          # outbox events, worker, brokers, Publication, consumer inbox
│   ├── listeners/       # SagaListener and the shipped listeners
│   ├── hooks/           # step hooks
│   ├── triggers/        # starting sagas from events
│   ├── replay/          # snapshots, replay, time travel
│   ├── compliance/      # encryption, access control and audit for replay
│   ├── tenant/          # tenant scoping and per-tenant encryption
│   ├── regions/         # region-assigned steps and regional workers
│   └── events.py        # the saga lifecycle events (ADR-033)
├── choreography/        # participants, engine, buses, state, tracker, relay, protocol
├── versioning/          # saga versions and context migration
├── projections/         # read models rebuilt from saga events
├── integrations/        # web frameworks, CDC, schema registry, Fluss/Iceberg/Flink SQL
├── analytics/           # the DuckDB medallion pipeline
├── observability/       # metrics, tracing, logging; Mermaid diagrams
├── visualization/       # dashboard server and Gradio monitor
├── storage/transfer/    # re-export of the storage transfer service
├── cli/                 # the sagaz command
├── dry_run.py           # validation and simulation without side effects
└── testing/             # chaos testing
```

---

## Orchestration

### `sagaz.core.decorators`: the declarative `Saga`

`sagaz.Saga` is the saga class users subclass ([ADR-015](adr/adr-015-unified-saga-api.md)).
Methods marked `@action` (or `@step`) are steps, `@compensate` names the compensation of a
step, and `@forward_recovery` the handler that decides what to do when a step fails after a
pivot. `add_step()` builds the same saga without a class. `Saga.run(context)` returns the
final context or raises `SagaFailedError`.

On construction the saga collects its steps and builds a `SagaExecutionGraph` from their
`depends_on`. A run is carried out by an execution engine (`_execution.py` and its mixins):

- **Levels.** Steps whose dependencies completed run together; a parallel level follows
  its `ParallelFailureStrategy` (`sagaz.core.strategies`: fail fast, wait for all, or fail
  fast with a grace period).
- **Attempts.** Each step runs with its retries, backoff and timeout; a saga-level
  deadline bounds the whole run.
- **Durability.** The run is saved to the saga storage at the start (an atomic insert, so
  a `saga_id` runs once per storage), after each level and at the outcome
  (`_durability.py`). With `storage_layout="unified"`, each transition is one write to the
  saga log instead.
- **Idempotency keys.** A step with an `idempotency_key` claims it, per tenant and across
  sagas. A step whose key already completed is not run again; one whose key was claimed
  but not completed fails as in doubt, without running (`_idempotency.py`).
- **Compensation.** On failure the completed steps are compensated in reverse dependency
  order; compensations of independent steps can run in parallel.
- **Pivots and forward recovery.** Completed pivots and their ancestors are not
  compensated; a step that fails after a pivot can be retried, skipped or stopped for a
  person, who later resumes or resolves the saga (`_pivot.py`, `_forward.py`,
  `_resume.py`, `_recovery_api.py`).
- **Regions.** A step declared with `region=` is sent to that region's worker
  (`_regions.py`, see `sagaz.core.regions`).
- **State chart.** With `use_step_statechart=True` the saga and each step are regions of
  one chart, persisted with the saga ([ADR-040](adr/adr-040-statechart-saga-lifecycle.md)).
- **Event sourcing and snapshots.** The engine records lifecycle events and replay
  snapshots when the saga opts in.

### `sagaz.core.saga`: the classic engine

`sagaz.core.saga.Saga` (with `SagaStep`) is the imperative engine that came before
`sagaz.Saga`. It is deprecated since 2.6.0 and removed in 3.0; see
[Migrating from the classic Saga](../releases/migrating-from-the-classic-saga.md).

### `sagaz.core.execution`

| Module | Responsibility |
|---|---|
| `graph/` | `SagaExecutionGraph`: the dependency graph used forward for execution and reversed for compensation ([ADR-022](adr/adr-022-compensation-result-passing.md)) |
| `state_machine.py` | `SagaStateMachine` and `SagaStepStateMachine`: the saga and step state charts (python-statemachine) |
| `step_statechart.py` | The chart with one region per step (ADR-040 phase 2) |
| `pivot.py` | Pivot types, taint propagation and `RecoveryAction` ([ADR-023](adr/adr-023-pivot-irreversible-steps.md)) |
| `orchestrator.py` | `SagaOrchestrator`: runs several sagas and keeps their outcome and statistics |

The statuses and their transitions are in the
[saga state machine](diagrams/saga-state-machine.md) diagram.

### Supporting packages

| Package | Responsibility |
|---|---|
| `sagaz.core.context` | `SagaContext`, the data shared by the steps; large values can be offloaded to external storage and streamed |
| `sagaz.core.config` | `SagaConfig` and `configure()`: the storage, broker, saga log, outbox, publication and observability settings used by default |
| `sagaz.core.env` | Loading `.env` files and substituting variables in configuration ([ADR-042](adr/adr-042-environment-variable-management.md)) |
| `sagaz.core.types` | `SagaStatus`, `SagaStepStatus`, `ParallelFailureStrategy`, `SagaResult` |
| `sagaz.core.exceptions` | `SagaFailedError`, `SagaAlreadyExistsError`, `SagaPersistenceError` and the rest |
| `sagaz.core.listeners` | `SagaListener` and the logging, metrics, tracing and outbox listeners ([ADR-036](adr/adr-036-lifecycle-hooks-observers.md)). Listeners of both coordination styles are called through one helper that logs and skips a listener that raises or is too slow |
| `sagaz.core.hooks` | Per-step hooks, such as publishing to the outbox when a step succeeds |
| `sagaz.core.triggers` | `@trigger`, `fire_event`, the trigger engine and its cron and broker sources ([ADR-025](adr/adr-025-event-driven-triggers.md)) |
| `sagaz.core.replay` | `ReplayConfig`, snapshot capture, `SagaReplay` (replay from a checkpoint with a context override) and `SagaTimeTravel` ([ADR-024](adr/adr-024-saga-replay.md)) |
| `sagaz.core.compliance` | `ComplianceManager`: context encryption, GDPR erasure, access control and audit for replay ([ADR-037](adr/adr-037-compliance-data-governance.md)) |
| `sagaz.core.tenant` | `tenant_scope`, `system_scope` and the tenant registry; storage backends scope every read and write to the current tenant; per-tenant encryption keys ([ADR-020](adr/adr-020-multi-tenancy.md)) |
| `sagaz.core.regions` | `MultiRegionCoordinator` and the regional worker: region-assigned steps travel over a region's bus, and fail over only within the same jurisdiction ([ADR-034](adr/adr-034-multi-region-coordination.md)) |
| `sagaz.core.events` | The lifecycle events (`SagaStarted`, `StepExecuted`, ..., `SagaPartiallyCommitted`, `SagaResumed`) recorded by the event store and the saga log ([ADR-033](adr/adr-033-event-sourcing-integration.md)) |

---

## Storage: `sagaz.core.storage`

| Part | Responsibility |
|---|---|
| `interfaces/` | `SagaStorage`, `OutboxStorage` and `SnapshotStorage`: the contracts every backend implements |
| `backends/` | memory, SQLite, PostgreSQL and Redis saga and outbox storage; snapshot storage on PostgreSQL, Redis, S3 and the filesystem |
| `manager.py`, `factory.py` | `StorageManager` (`create_storage_manager(url)`): one facade for saga and outbox storage, on one backend or two ([ADR-016](adr/adr-016-unified-storage-layer.md)); `create_storage()` for saga storage alone |
| `event_store/` | `SagaEventStore` (memory, SQLite, PostgreSQL) and the recorder: an opt-in history of a saga's lifecycle events, with snapshots ([ADR-033](adr/adr-033-event-sourcing-integration.md)) |
| `saga_log/` | The unified saga log, `SagaLogStore` on memory, SQLite and PostgreSQL ([ADR-041](adr/adr-041-unified-saga-log.md)); see below |
| `transfer/` | `TransferService`: copying saga and outbox data between backends. `sagaz.storage.transfer` re-exports it, and `SagaStorageMigrator` (`sagaz.storage.migration`) wraps it for `sagaz migrate` |
| `core/` | Shared errors, serialization, health checks and connection management |

### The unified saga log

`SagaLogStore.write()` applies one `LogWrite` atomically: the transaction row and its
version-checked status change, the activities (steps or handled events), the appended log
events, and the outbox messages they produce. Orchestrated sagas with
`storage_layout="unified"` write through an adapter (`saga_log/event_store.py`) that turns
each lifecycle event into one `LogWrite`, so the event-sourcing view reads the same log.
Choreography participants with `saga_log=` write their actions, deliveries and deadlines
to the same tables. The log also holds the export cursor that analytics and the Fluss
export read from (`export.py`), and `migrate.py` copies the classic layout into it
(`sagaz migrate unify`).

The tables, the store API and the delivery rules are in the
[saga log reference](../reference/saga-log.md).

---

## Outbox: `sagaz.core.outbox`

| Module | Responsibility |
|---|---|
| `types.py`, `state_machine.py` | `OutboxEvent`, `OutboxConfig`, `OutboxStatus` and the valid status transitions |
| `worker.py` | `OutboxWorker`: claims pending events in batches, publishes each to a broker, marks it sent, and on failure retries it or moves it to the dead letter queue. It can be fed by a CDC source instead of polling (`_worker_cdc.py`) |
| `brokers/` | `MessageBroker` implementations: memory, Kafka, RabbitMQ, Redis Streams; `create_broker()` |
| `publication.py` | `Publication`: which lifecycle events of a unified orchestrated saga become outbox messages, and under which public event type |
| `consumer_inbox.py` | `ConsumerInbox`: consumer-side deduplication per tenant, consumer and event id |
| `optimistic_publisher.py` | Publishing right after the commit, with the worker as fallback |
| `dlq_validator.py`, `error_classifier.py` | Classifying publish errors and validating dead-letter replays ([ADR-038](adr/adr-038-dlq-observability.md)) |

Events reach the outbox in three ways: a `Publication` in a unified saga's `LogWrite`, a
choreography participant's emit on the unified log, or an `OutboxSagaListener` (or your
own code) inserting into an `OutboxStorage`. The PostgreSQL storage claims rows with
`FOR UPDATE SKIP LOCKED`. The broker publishes an event under its event type (the Kafka
topic, the RabbitMQ routing key) with `aggregate_id`, which defaults to the saga id, as the
message key. The table definitions are in
[`_outbox_schema.py`](https://github.com/brunolnetto/sagaz/blob/develop/sagaz/core/storage/backends/postgresql/_outbox_schema.py).

---

## Choreography: `sagaz.choreography`

| Part | Responsibility |
|---|---|
| `saga.py`, `decorators.py` | `ChoreographedSaga`: a participant whose `@on_event` methods handle event types, with `@compensate` and `@forward_recovery` handlers; `emit()` and `begin()` |
| `engine.py` | `ChoreographyEngine`: subscribes the participants' handlers to a bus, and delivers each event with deduplication, tenancy, retries, timeouts and compensation (`_dispatch.py`) |
| `events.py`, `buses/` | `Event` and `AbstractEventBus` (defined in `sagaz.core._bus`); the in-process `EventBus` and the Redis Streams, Kafka and RabbitMQ buses |
| `state/` | Participant state: the actions each participant completed per transaction, its deliveries, deadlines and stops; memory, SQLite, PostgreSQL, or the unified saga log |
| `relay.py` | `ChoreographyRelay`: an `OutboxWorker` with an `EventBusBroker`, which publishes the saga log's outbox on the bus |
| `tracker.py`, `_transaction.py` | `ChoreographyTracker`: derives each transaction's status from the events it observes, or from the saga log; can be partitioned by correlation id |
| `_deadlines.py` | `DeadlineWatcher`: publishes `choreography.compensate` for a transaction whose deadline expired, on behalf of the participant that owns it |
| `_pivot.py`, `_recovery.py`, `_recovering.py` | Pivot handlers and their `choreography.pivoted` notice; forward recovery after a pivot ([ADR-045](adr/adr-045-choreography-forward-recovery.md)) |
| `protocol.py`, `choreographer.py`, `_roles.py`, `_stamp.py` | The shared blueprint (`Choreography`, `Role`), role scripts (`Choreographer`, `RoleScript`), role enforcement and the version stamp on events ([ADR-044](adr/adr-044-choreography-blueprint-and-role-scripts.md)) |
| `_causal.py`, `_late.py`, `_tombstone.py`, `_holds.py` | Causal order, late events and late handlers ([time axes](../reference/time-axes.md)) |

---

## Around the core

| Package | Responsibility |
|---|---|
| `sagaz.versioning` | Semantic saga versions, a version registry, context migration and version resolution ([ADR-018](adr/adr-018-saga-versioning.md)) |
| `sagaz.projections` | `SagaSummaryProjection`: a saga's state rebuilt from its events, also stored as the event store's snapshot |
| `sagaz.integrations` | FastAPI, Flask and Django helpers ([ADR-028](adr/adr-028-framework-integration.md)); CDC sources, PostgreSQL logical replication and Debezium ([ADR-011](adr/adr-011-cdc-support.md)); the schema registry ([ADR-014](adr/adr-014-schema-registry.md)); Fluss, Iceberg and Flink SQL export ([ADR-013](adr/adr-013-fluss-iceberg-analytics.md)) |
| `sagaz.analytics` | `SagaAnalyticsPipeline`: Bronze, Silver and Gold tables in DuckDB, from the saga storage or the saga log ([ADR-043](adr/adr-043-sqldim-analytics-pipeline.md)) |
| `sagaz.observability` | Prometheus metrics, tracing, structured logging and stall detection (`monitoring/`); Mermaid diagrams of sagas (`visualization/`) |
| `sagaz.visualization` | The dashboard server with live events, and the Gradio monitor ([ADR-035](adr/adr-035-saga-visualization-ui.md), [ADR-039](adr/adr-039-gradio-ui-monitor.md)) |
| `sagaz.cli` | The `sagaz` command: project scaffolding, local and cloud deployment, `saga`, `choreography`, `event-log`, `replay`, `dlq`, `migrate`, `tenant`, `region`, `schema`, `analytics`, `monitor` ([ADR-027](adr/adr-027-project-cli.md), [ADR-032](adr/adr-032-cli-command-organization.md)) |
| `sagaz.dry_run` | Validating and simulating a saga without side effects ([ADR-019](adr/adr-019-dry-run-mode.md)) |
| `sagaz.testing` | Chaos testing ([ADR-017](adr/adr-017-chaos-engineering.md)) |

---

## How they interact

```mermaid
graph LR
    Saga["sagaz.Saga<br/>(core.decorators)"] --> Graph["execution graph<br/>and state chart"]
    Saga --> Listeners["listeners"]
    Saga --> Storage["saga storage<br/>(classic)"]
    Saga --> Log["saga log<br/>(unified)"]
    Saga --> Regions["regional workers"]
    Listeners --> OutboxStore["outbox storage"]
    Log --> OutboxStore
    OutboxStore --> Worker["OutboxWorker"]
    Worker --> Broker["outbox broker"]
    Worker --> Bus["choreography bus<br/>(ChoreographyRelay)"]
    Participant["ChoreographedSaga<br/>+ ChoreographyEngine"] --> PState["participant state<br/>or saga log"]
    Participant --> Bus
    Bus --> Participant
    Bus --> Tracker["ChoreographyTracker"]
    Log --> Analytics["analytics, export,<br/>monitor, CLI"]
    Storage --> Analytics
```

- **Configuration.** `configure(SagaConfig(...))` sets the default storage, saga log,
  broker, publication and listeners; a saga's `Meta` and class attributes override them.
- **Tenancy.** Every store reads and writes in the tenant scope of the running code; the
  outbox worker and exporters run in the system scope across tenants.
- **Events.** Orchestrated sagas produce lifecycle events (`sagaz.core.events`) that the
  event store or the saga log record; only the ones a `Publication` selects become
  messages. Choreography participants produce business events and control events
  (`choreography.compensate`, `choreography.compensated`, `choreography.pivoted`).

---

## Next steps

- [Data flow](dataflow.md) - Event flow through the system
- [Architecture Decisions](decisions.md) - Why we made these choices
