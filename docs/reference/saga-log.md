# Saga log reference

The tables, write semantics and delivery rules of the unified saga log
([ADR-041](../architecture/adr/adr-041-unified-saga-log.md)). How to record sagas on it,
publish through it and run choreography on it is in [Unified saga log](../library/state/unified-saga-log.md).

## Tables

| Table | One row per |
|---|---|
| `saga_transaction` | distributed transaction: `coordination` is `orchestrated` or `choreographed`, plus its `flow`, `status`, `initiator`, and `version` for optimistic concurrency |
| `saga_activity` | unit of work of one participant: a step, or a handled event with a compensation. `__transaction__` rows mark a participant's end of a transaction, and the compensation tombstone |
| `saga_log_event` | log entry, **append-only**, numbered per transaction (`sequence`). It has `kind`, `source`, `causation_id` and `payload`, its event time `occurred_at` (the publisher's) and its recording time `recorded_at`, when the log appended it ([time axes](time-axes.md)) |
| `saga_snapshot` | projection or replay snapshot |
| `saga_participant` | service, with the database role it writes as |
| `saga_delivery` | event consumed by a participant |
| `saga_deadline` | time limit owned by a participant, with its lease; `event_due_at` for an event-time deadline |

Every table is tenant-scoped (ADR-020). The outbox table, `saga_outbox`, has a
`log_event_id` column.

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

A `LogWrite` is applied atomically, in this order:

1. insert the transaction, once;
2. change its status if it is still at `expected_version`, or raise `ConcurrencyError`;
3. append the events;
4. upsert the activities;
5. set or clear deadlines.

The stores are `postgresql://` (the reference), `sqlite://<path>`, `redis://` (or
`rediss://`) and `memory://`.

### Redis

On Redis the tables above are keys under one hash tag, `{sagaz:log}` by default:

- a transaction is a JSON value;
- its activities are a hash;
- its events are a list, whose length gives the next `sequence`;
- the log in commit order is a list that `read_committed` reads by position.

Records keep the columns of the SQL tables. A write watches the keys it reads, and queues
everything in one `MULTI`, its outbox messages included. When another client changed a
watched key, nothing is written and the write starts again. So concurrent writers never
share a `sequence`, and one of two racing status changes gets `ConcurrencyError`.

## When a write fails

The log is the saga's record, so a transition it could not record stops the run. The
write is atomic: a failed one commits neither its event, nor its activity, nor its status
change.

| The write that fails | What happens |
|---|---|
| `SagaStarted` | `SagaPersistenceError`; no step runs, no transaction exists |
| `StepExecuted` | The step counts as failed: no later step runs, and the steps that ran (that one included) are compensated. `run()` raises `SagaFailedError` caused by the `SagaPersistenceError` |
| `SagaCompleted` | `SagaPersistenceError`: every step ran, but the run does not report success, and no `on_saga_complete` listener is called |
| An event of a failing run (`StepFailed`, `CompensationStarted`, `StepCompensated`, the outcome) | Logged, and added as a note to the error raised; the original failure stays the cause |

Sagaz cannot undo a step's own effects through the log: the step, not sagaz, commits
an HTTP call or a write to another database. The rule guarantees two things: sagaz never
reports a durable success the log does not hold, and it compensates the steps it ran.

`SagaConfig(tolerate_persistence_errors=True)` turns the rule off;
`Saga(tolerate_persistence_errors=True)` does the same for the imperative engine. A failed
write is then logged and counted (`sagaz_event_store_events_total{outcome="error"}`), and
the saga goes on. The log may then miss transitions of a saga that completed.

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

- **Delivery:** at least once. A message whose publication fails, for example because
  the bus is down, is retried on the next relay poll. After `max_retries` attempts (100
  by default) it goes to the outbox dead letter. Participants deduplicate by `event_id`.
  The relay can also run from CDC (ADR-011).

## Compatibility

`sagaz migrate unify` copies a 2.x database into the log
([Migrating to 3.0](../releases/migrating-to-3.0.md)). The log's tables replace these 2.x
tables:

| Saga log table | 2.x tables |
|---|---|
| `saga_transaction` | `sagas`, the tracker's `choreography` records |
| `saga_activity` | `saga_steps`, `choreography_actions`, `choreography_transactions` |
| `saga_log_event` | `saga_events`, the events inside tracker records |
| `saga_snapshot` | `saga_event_snapshots`, `saga_snapshots` |
| `saga_delivery` | `choreography_deliveries`, `consumer_inbox` |
| `saga_deadline` | `choreography_deadlines` |

On Redis, records keep the columns of the SQL tables, so
`sagaz migrate unify --source redis://...` copies classic Redis sagas into a log on the
same server.

On Redis, `delete_deliveries` and `SagaLogParticipantState.prune` find only deliveries
finished by 3.0 or later: the index of finished deliveries by age is new in 3.0.
