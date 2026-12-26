# Unified saga log

This guide shows how to make sagas record on the saga log, publish some of their
events, and run choreography and analytics on it.

The saga log is **one OLTP model** that orchestrated and choreographed sagas both write
to. It is the only record of a saga's state. Other pages cover the rest:

- its tables, the store API and the delivery rules: the
  [saga log reference](../../reference/saga-log.md);
- why it exists: [ADR-041](../../architecture/adr/adr-041-unified-saga-log.md);
- sharing its database between services: [Saga log database](../../infrastructure/saga-log-database.md);
- migrating data into it: [Saga log maintenance](../../operations/saga-log-maintenance.md);
- exporting it: [Streaming and historical analytics](../../operations/analytics.md#exporting-the-log).

## Record orchestrated sagas

Name the log for one saga in its `Meta`, or for every saga in `SagaConfig`:

```python
class OrderSaga(Saga):
    class Meta:
        saga_log = "postgresql://..."       # sqlite://, redis://, memory:// or a SagaLogStore
        participant = "orders-service"      # who runs the steps (default: "orchestrator")
        snapshot_threshold = 50

configure(SagaConfig(saga_log="postgresql://..."))  # all sagas
```

Without a log, a config records on an in-memory log of its own, lost on exit.

Four stores keep the log, all with the same contract:

| Store | URL |
|---|---|
| `InMemorySagaLogStore` | `memory://` |
| `SQLiteSagaLogStore` | `sqlite://<path>` |
| `PostgreSQLSagaLogStore` | `postgresql://` |
| `RedisSagaLogStore` | `redis://`, `rediss://` |

On Redis, a write is one `MULTI` over keys that share one hash tag: `{sagaz:log}`, set
with `prefix=`. So it works on a cluster too. Run the server with AOF: a write is only
as durable as the server's persistence settings make it.

### What one transition writes

Each lifecycle transition is **one** atomic write of three things:

- the lifecycle event, such as `SagaStarted`, `StepExecuted` or `SagaCompleted`;
- the step's activity: status, attempt, region, result, error and duration;
- the transaction's status change, checked against its `version`.

So the current state and the log cannot diverge. The
[saga lifecycle](../../reference/saga-lifecycle.md) lists the events, the statuses and
the transitions between them.

When the saga ends, or stops in `forward_recovery` after a
[pivot](../orchestration/pivots-and-forward-recovery.md), the transaction stores its
accumulated context: the initial context plus the step results.

A transition the log cannot record stops the run.
[When a write fails](../../reference/saga-log.md#when-a-write-fails) says what happens
for each write.

The log includes event sourcing: there is no separate event store. Projections,
snapshots and `sagaz event-log --saga-log-url ...` read the log: see
[event sourcing](event-sourcing.md).

Recording on the log costs about the same as writing to a separate event store: 0.93×
per event on SQLite, where the commit to disk dominates both.

### Publish events through the outbox {#publishing-events-through-the-outbox}

A saga's lifecycle events are its execution history, not messages for other services.
To publish some of them, name them in a `Publication`. Each selected event becomes one
outbox message, queued in the **same transaction** as the transition that produced it.
Nothing else is published.

```python
from sagaz.core.outbox import Publication

class OrderSaga(Saga):
    class Meta:
        saga_log = "postgresql://..."
        publish = Publication(
            {
                "SagaCompleted": "order.placed",          # lifecycle event -> public type
                "SagaRolledBack": "order.cancelled",
                "StepExecuted:charge": "payment.charged", # one step; wins over "StepExecuted"
            },
            payload=lambda event, context: {"order_id": context["order_id"]},
        )
```

`SagaConfig(publish=...)` sets a default for every saga.

- **Payload.** Without `payload=`, a message carries identity only: `saga_id`,
  `saga_name`, `tenant_id`, `lifecycle_event`, `lifecycle_event_id` and `occurred_at`.
  Step events add `step_name`, and failures add `error_type`.
- **Private data.** Step results, error messages and the context can hold private data.
  So only `payload=` publishes them. It gets the event and a read-only view of the
  context accumulated so far.
- **A payload function that raises** fails the write, and with it the saga, like any
  [failed write](../../reference/saga-log.md#when-a-write-fails).
- **Identity, ordering and relay** are in
  [Delivery and ordering](../../reference/saga-log.md#lifecycle-events-published-through-the-outbox).
  Delivery is at least once, and consumers deduplicate on `event_id`.
- **Your own writes.** A `Publication` covers what sagaz writes. A step's own database
  writes are not part of the log's transaction. To publish atomically with them, insert
  into the outbox on the same connection:
  `PostgreSQLOutboxStorage.insert(event, connection=conn)`. See
  [what commits atomically](../../reference/execution-guarantees.md#what-commits-atomically).

An `OutboxSagaListener`, which a `SagaConfig` with a broker adds, does not do this: it
publishes after the transition, through its own storage.

## Run choreography on the log {#choreography-on-the-log}

Give the engine and the tracker the log:

```python
engine = ChoreographyEngine(bus, choreography=checkout, saga_log="postgresql://...")
tracker = ChoreographyTracker(bus, choreography=checkout, saga_log="postgresql://...")
```

- **Atomic record-and-publish.** When a handler `emit()`s, one database transaction
  records the action it completed, appends the new event to the log and queues it in the
  outbox. `engine.relay`, the standard `OutboxWorker` with an `EventBusBroker`, then
  publishes the outbox on the bus. A crash cannot lose the state change or the event
  alone.
- **Starting.** `begin()` also inserts the `choreographed` transaction, with its `flow`
  (the event type) and `initiator`.
- **Participant state on the log's tables:**
    - a completed action is a `saga_activity`, with its triggering event kept for
      compensation;
    - the end of a participant's part is its `__transaction__` marker, and `compensated`
      is its tombstone;
    - deliveries are `saga_delivery` rows, and deadlines are `saga_deadline` rows.

  Replicas of a participant share them through the database, so any replica can
  compensate what another did.
- **Delivery:** see [Delivery and ordering](../../reference/saga-log.md#choreography).
- **The tracker is a projection.** `ChoreographyTracker` derives a transaction's status
  from its log entries and keeps the transaction row's `status` in step.
  `sagaz choreography status <id> --saga-log-url postgresql://...` reads the same
  projection.

The [choreography guide](../choreography/services.md) shows how to run each participant
as a service with its own log.

## Run analytics on the log

`SagaAnalyticsPipeline` reads the log directly. Install `sagaz[analytics]`:

```python
async with create_saga_log_store("postgresql://...") as log:
    with SagaAnalyticsPipeline(log) as pipeline, system_scope():
        await pipeline.run()
        pipeline.query(SagaQueries.FLOW_SUMMARY)   # orchestrated and choreographed, per flow
```

The log is the pipeline's only source: a saga storage raises a `TypeError` that names
the log. Every Gold report works on the log.

`FLOW_SUMMARY` gives one row per coordination style and flow. Each row counts completed,
rolled back, partially committed, forward recovery, failed and in-flight transactions,
with the compensation rate and the p50 and p95 durations.
[Status columns](../../reference/lifecycle-reports.md#status-columns) lists the columns.
