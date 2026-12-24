# Saga log reference

Tables, write semantics and delivery rules of the unified saga log
([ADR-041](../architecture/adr/adr-041-unified-saga-log.md)). How to record sagas on it,
publish through it and run choreography on it is in [Unified saga log](../library/state/unified-saga-log.md).

## Tables

| Table | One row per | Replaces |
|---|---|---|
| `saga_transaction` | distributed transaction: `coordination` is `orchestrated` or `choreographed`, plus its `flow`, `status`, `initiator`, and `version` for optimistic concurrency | `sagas`, the tracker's `choreography` records |
| `saga_activity` | unit of work of one participant: a step, or a handled event with a compensation. `__transaction__` rows mark a participant's end of a transaction, and the compensation tombstone | `saga_steps`, `choreography_actions`, `choreography_transactions` |
| `saga_log_event` | log entry, **append-only**, numbered per transaction (`sequence`), with `kind`, `source`, `causation_id`, `payload`, its event time `occurred_at` (the publisher's) and its recording time `recorded_at` (when the log appended it; see [time axes](time-axes.md)) | `saga_events`, the events inside tracker records |
| `saga_snapshot` | projection or replay snapshot | `saga_event_snapshots`, `saga_snapshots` |
| `saga_participant` | service, with the database role it writes as | — |
| `saga_delivery` | event consumed by a participant | `choreography_deliveries`, `consumer_inbox` |
| `saga_deadline` | time limit owned by a participant, with its lease; `event_due_at` for an event-time deadline (#749) | `choreography_deadlines` |

Every table is tenant-scoped (ADR-020). `saga_outbox` gains `log_event_id`.

## The store

```python
from sagaz.core.storage.saga_log import (
    Coordination, EventKind, LogEvent, LogWrite, StatusChange, Transaction,
    create_saga_log_store,
)

async with create_saga_log_store("postgresql://...") as log:
    await log.write(LogWrite(                       # one database transaction
        transaction=Transaction("t-1", "order", Coordination.ORCHESTRATED, initiator="orders"),
        events=[LogEvent("t-1", "SagaStarted", EventKind.LIFECYCLE, source="orders")],
    ))
    await log.write(LogWrite(status=StatusChange("t-1", "completed", expected_version=1)))
    events = await log.events("t-1")                # in sequence order
```

A `LogWrite` is applied atomically: insert the transaction (once), change its status
if it is still at `expected_version` (`ConcurrencyError` otherwise), append the events,
upsert the activities, then set or clear deadlines. Stores: `postgresql://`
(reference), `sqlite://<path>`, `redis://` (or `rediss://`) and `memory://`.

On Redis the tables above are keys under one hash tag (`{sagaz:log}` by default): a
transaction is a JSON value, its activities a hash, its events a list (the list length
gives the next `sequence`), and the log in commit order a list that `read_committed`
reads by position. A write watches the keys it reads and queues everything, its outbox
messages included, in one `MULTI`; when another client changed a watched key, nothing is
written and the write starts again, so concurrent writers never share a `sequence` and
one of two racing status changes gets `ConcurrencyError`. Records keep the columns of
the SQL tables, so `sagaz migrate unify --source redis://...` copies classic Redis sagas
into a log on the same server.

## When a write fails

The log is the saga's record, so a transition it could not record stops the run
(#688). The write is atomic: a failed one commits neither its event, nor its activity,
nor its status change.

| The write that fails | What happens |
|---|---|
| `SagaStarted` | `SagaPersistenceError`; no step runs, no transaction exists |
| `StepExecuted` | The step counts as failed: no later step runs, and the steps that ran (that one included) are compensated. `run()` raises `SagaFailedError` caused by the `SagaPersistenceError` |
| `SagaCompleted` | `SagaPersistenceError`: every step ran, but the run does not report success, and no `on_saga_complete` listener is called |
| An event of a failing run (`StepFailed`, `CompensationStarted`, `StepCompensated`, the outcome) | Logged, and added as a note to the error raised; the original failure stays the cause |

Sagaz cannot undo a step's own effects through the log: an HTTP call or a write to
another database is committed by the step, not by sagaz. What the rule guarantees is that
sagaz never reports a durable success the log does not hold, and that the steps it ran
are compensated.

`SagaConfig(tolerate_persistence_errors=True)` (or `Saga(tolerate_persistence_errors=True)`
for the imperative engine) restores the earlier behavior: a failed write is logged and
counted (`sagaz_event_store_events_total{outcome="error"}`) and the saga goes on, so the
log may miss transitions of a saga that completed. An ADR-033 event store
(`storage_strategy="event_sourced"`) is an optional history and keeps that behavior
always.

## Delivery and ordering

### Lifecycle events published through the outbox

Messages queued by a `Publication` (see [Publishing events through the outbox](../library/state/unified-saga-log.md#publishing-events-through-the-outbox)):

- **Identity.** Each row has its own `event_id`, kept across redeliveries. Its
  `log_event_id` column and header point at the saga-log event it came from.
- **Ordering and tenant.** The partition key is the saga id, so a broker keeps one
  saga's messages in order. The row takes the tenant of the write.
- **Relay.** The rows are ordinary outbox rows: give `log.outbox_storage()` to an
  `OutboxWorker`, or relay them with CDC. Retries, the dead-letter queue and serializers
  apply as usual. Delivery is at least once: consumers deduplicate on `event_id`.

### Choreography

Events a handler `emit()`s on the log (see [Choreography on the log](../library/state/unified-saga-log.md#choreography-on-the-log)):

- **Delivery:** at least once. A message whose publication fails, for example
  because the bus is down, is retried on the next relay poll, up to `max_retries`
  times (100 by default), and then goes to the outbox dead letter. Participants
  deduplicate by `event_id`. The relay can also run from CDC (ADR-011).
