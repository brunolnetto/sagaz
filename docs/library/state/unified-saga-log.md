# Unified saga log

The unified saga log is **one OLTP model** that orchestrated and choreographed sagas
both write to. Design: [ADR-041](../../architecture/adr/adr-041-unified-saga-log.md).
Its tables, the store API and the delivery rules are in the
[saga log reference](../../reference/saga-log.md). Sharing its database between services
is in [Saga log database](../../infrastructure/saga-log-database.md); migrating data into
it is in [Saga log maintenance](../../operations/saga-log-maintenance.md), and exporting
it in [Streaming and historical analytics](../../operations/analytics.md#exporting-the-log).

## Recording orchestrated sagas

Every saga records on the saga log, the only layout since 3.0.0
([Migrating to 3.0](../../releases/migrating-to-3.0.md)). Name the log per saga, or for
every saga through `SagaConfig`; without one, a config records on an in-memory log of
its own, lost on exit:

```python
class OrderSaga(Saga):
    class Meta:
        saga_log = "postgresql://..."       # sqlite://, redis://, memory:// or a SagaLogStore
        participant = "orders-service"      # who runs the steps (default: "orchestrator")
        snapshot_threshold = 50

configure(SagaConfig(saga_log="postgresql://..."))  # all sagas
```

Each lifecycle transition is **one** atomic write: the event (`SagaStarted`,
`StepExecuted`, `StepFailed`, `CompensationStarted`, `StepCompensated`,
`StepCompensationFailed`, `SagaCompleted`, `SagaRolledBack`, `SagaFailed`,
`SagaPartiallyCommitted`, `SagaStoppedForRecovery`, `SagaResumed`, `SagaResolved`), the
step's activity (status, attempt, region, result, error, duration) and the transaction's
status change, checked against its `version`: `executing` → `compensating` →
`completed` / `rolled_back` / `partially_committed` / `failed`, or `executing` →
`forward_recovery` after a [pivot](../orchestration/pivots-and-forward-recovery.md), then
back to `executing` (`SagaResumed`) or to `completed` / `partially_committed`
(`SagaResolved`). The current state and the log cannot diverge. When the saga ends, or
stops in `forward_recovery`, its accumulated context (the initial context plus step
results) is stored on the transaction.

Four stores keep the log, all with the same contract: `InMemorySagaLogStore`
(`memory://`), `SQLiteSagaLogStore` (`sqlite://<path>`), `PostgreSQLSagaLogStore`
(`postgresql://`) and `RedisSagaLogStore` (`redis://`, `rediss://`). On Redis a write is
one `MULTI` over keys that share one hash tag (`{sagaz:log}`, set with `prefix=`), so it
works on a cluster too; run the server with AOF, because a write is as durable as its
persistence settings make it.

The log includes event sourcing: there is no separate event store. The ADR-033 view
reads the log, so projections, snapshots and `sagaz event-log --saga-log-url ...` work
as before.

A transition the log cannot record stops the run (#688); what happens for each write is
in [When a write fails](../../reference/saga-log.md#when-a-write-fails).

Recording costs about the same as the ADR-033 event store: 0.93× per event on SQLite,
where both are dominated by the commit to disk.

### Publishing events through the outbox

A saga's lifecycle events are its execution history, not messages for other services.
To publish some of them, name them in a `Publication`. Each selected event becomes one
outbox message, queued in the **same transaction** as the transition that produced it
(#687). Nothing else is published.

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

`SagaConfig(publish=...)` sets a default for every unified saga. In the classic layout, a `Publication` is
refused: there, `OutboxSagaListener` publishes after the callback, through its own storage,
not atomically with the saga's state.

- **Payload.** Without `payload=`, a message carries identity only: `saga_id`,
  `saga_name`, `tenant_id`, `lifecycle_event`, `lifecycle_event_id`, `occurred_at`, plus
  `step_name` for step events and `error_type` for failures. Step results, error messages
  and the context can hold private data, so they are published only through `payload=`,
  which gets the event and a read-only view of the context accumulated so far (initial
  context plus step results). A payload function that raises fails the write, and with
  it the saga, like any [failed write](../../reference/saga-log.md#when-a-write-fails).
- **Identity, ordering and relay.** See
  [Delivery and ordering](../../reference/saga-log.md#lifecycle-events-published-through-the-outbox):
  delivery is at least once and consumers deduplicate on `event_id`.
- **Your own writes.** This covers what sagaz writes. A step's own database writes are
  not part of the log's transaction. To publish atomically with them, insert into the
  outbox on the same connection (`PostgreSQLOutboxStorage.insert(event, connection=conn)`);
  see [execution guarantees](../../reference/execution-guarantees.md#what-commits-atomically).

## Choreography on the log

Give the engine the log. Participant state then lives on the unified tables, and
publishing becomes atomic:

```python
engine = ChoreographyEngine(bus, choreography=checkout, saga_log="postgresql://...")
tracker = ChoreographyTracker(bus, choreography=checkout, saga_log="postgresql://...")
```

- **Atomic record-and-publish.** When a handler `emit()`s, one database transaction
  records the action it completed, appends the new event to the log and queues it
  in the outbox. `begin()` also inserts the `choreographed` transaction, with its
  `flow` (the event type) and `initiator`. `engine.relay`, the standard
  `OutboxWorker` with an `EventBusBroker`, then publishes the outbox on the bus.
  Before, a crash between "state updated" and "event published" lost one of them.
- **Delivery:** see
  [Delivery and ordering](../../reference/saga-log.md#choreography).
- **Participant state on the unified tables:**
    - a completed action is a `saga_activity`, with its triggering event kept for
      compensation;
    - the end of a participant's part is its `__transaction__` marker
      (`compensated` is the tombstone of #446);
    - deliveries are `saga_delivery` rows and deadlines are `saga_deadline` rows.

  Replicas of a participant share them through the database, so any replica can
  compensate what another did.
- **The tracker is a projection.** With `saga_log`, `ChoreographyTracker` derives a
  transaction's status from its log entries (no JSON record) and keeps the
  transaction row's `status` in step. `sagaz choreography status <id> --saga-log-url
  postgresql://...` reads the same projection.

## Analytics

`SagaAnalyticsPipeline` reads the log directly (`sagaz[analytics]`). It is its only
source since 3.0: a saga storage raises `TypeError`, naming the log.

```python
async with create_saga_log_store("postgresql://...") as log:
    with SagaAnalyticsPipeline(log) as pipeline, system_scope():
        await pipeline.run()
        pipeline.query(SagaQueries.FLOW_SUMMARY)   # orchestrated and choreographed, per flow
```

Every existing Gold report works on the log. `FLOW_SUMMARY` adds one row per
coordination style and flow, with completed, rolled back, partially committed, forward
recovery, failed and in-flight counts, the compensation rate and p50/p95 durations (the
columns are listed in [the saga lifecycle](../../reference/lifecycle-reports.md#status-columns)). After `sagaz migrate unify`, the reports
match those 2.x gave from the old layout, apart from timings.
