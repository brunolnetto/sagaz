# Event-sourced sagas

Since 3.0.0 every saga is event-sourced: the [saga log](unified-saga-log.md) appends
every state change of a run (started, each step's result or failure, each
compensation, and the outcome) instead of overwriting one record, and the saga's
state is rebuilt from those events. You keep the complete history of every run.
Design: [ADR-033](../../architecture/adr/adr-033-event-sourcing-integration.md) for the
view on the events, [ADR-041](../../architecture/adr/adr-041-unified-saga-log.md) for
the log; issue #57.

It answers "what happened to this order, and when?" and serves as an audit trail,
such as for compliance (GDPR, HIPAA, PCI-DSS). There is nothing to opt in to:
`storage_strategy` and `event_store` were removed in 3.0.0, with the 2.x event store
backends (`InMemoryEventStore`, `SQLiteEventStore`, `PostgreSQLEventStore`,
`create_event_store`) and their `saga_events` and `saga_event_snapshots` tables.
`sagaz migrate unify` copies those tables into the log
([Migrating to 3.0](../../releases/migrating-to-3.0.md)).

```python
from sagaz import Saga, action, compensate


class OrderSaga(Saga):
    saga_name = "order"

    class Meta:
        saga_log = "postgresql://user:pass@db/sagaz"
        snapshot_threshold = 50                      # default: 50

    @action("reserve")
    async def reserve(self, ctx):
        return {"reservation_id": await stock.reserve(ctx["order_id"])}
```

## The events

| Event | Recorded when | Payload |
|---|---|---|
| `SagaStarted` | A run starts | `initial_context` |
| `StepExecuted` | A step's action succeeds | `step_name`, `step_result`, `duration_ms` |
| `StepFailed` | A step's action raises or times out | `step_name`, `error_type`, `error_message` |
| `CompensationStarted` | The saga starts undoing completed steps | `failed_step`, `error_type`, `error_message` |
| `StepCompensated` | A compensation succeeds | `step_name` |
| `StepCompensationFailed` | A compensation raises | `step_name`, `error_type`, `error_message` |
| `SagaCompleted` | Every step succeeded | `duration_ms` |
| `SagaRolledBack` | A step failed and the compensations succeeded | `duration_ms` |
| `SagaFailed` | A compensation failed, so effects remain | `error_message`, `duration_ms` |
| `SagaPartiallyCommitted` | A step failed after a pivot and every compensation that ran succeeded; the pivots and their ancestors stay done | `failed_step`, `error_type`, `error_message`, `pivot_steps`, `kept_steps`, `duration_ms` |
| `SagaStoppedForRecovery` | A step failed after a pivot and its forward recovery stopped; nothing was compensated, the saga waits (not terminal) | `failed_step`, `error_type`, `error_message`, `pivot_steps`, `reason`, `attempts`, `duration_ms` |
| `SagaResumed` | An operator resumed a saga stopped for forward recovery | `failed_step`, `resumed_by`, `skipped_steps`, `context_update`, `note` |
| `SagaResolved` | An operator settled a stopped saga without running it (terminal) | `resolution` (`completed` or `partially_committed`), `resolved_by`, `note`, `replayed_as` |

Every event also has an `event_id`, its `occurred_at` time (UTC), its `sequence` in the
saga's stream (1, 2, 3, ...), the `saga_name`, the `tenant_id` and an `event_version`.
Payloads are stored as JSON. Values without a JSON form, such as custom objects, are
stored as strings.

Running a saga again with the same `saga_id` (`allow_rerun=True`) appends to the same
stream. Its state then reflects the latest run, and `runs` counts the runs.

!!! warning "The stream keeps the context"
    `SagaStarted` stores the initial context and `StepExecuted` stores each step's
    result. Wrap the log in `EncryptedSagaLogStore` to encrypt them per tenant
    ([multi-tenancy](../orchestration/multi-tenancy.md)), or keep secrets out of the
    context.

## Reading a saga's history

From the command line:

```bash
sagaz event-log <saga-id> --saga-log-url postgresql://...
sagaz event-log <saga-id> --tenant acme --json     # events and state as JSON
```

The log URL can also come from `SAGAZ_SAGA_LOG_URL`.

```text
Saga 7f3c... (order, tenant default): rolled_back
     1  2026-11-18 14:23:04.692  SagaStarted
     2  2026-11-18 14:23:04.694  StepExecuted            reserve  0.1 ms
     3  2026-11-18 14:23:04.695  StepFailed              charge  ValueError: card declined
     4  2026-11-18 14:23:04.695  CompensationStarted     charge  ValueError: card declined
     5  2026-11-18 14:23:04.696  StepCompensated         reserve
     6  2026-11-18 14:23:04.696  SagaRolledBack          3.1 ms
```

From code:

```python
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.projections import load_projection

async with SagaLogEventStore(create_saga_log_store("postgresql://...")) as store:
    events = await store.load_stream(saga_id)        # every event, in order
    state = await load_projection(store, saga_id)    # SagaSummaryProjection
    print(state.status, state.failed_step, state.steps["charge"].error)
```

`SagaSummaryProjection` holds the status (`executing`, `compensating`, `completed`,
`rolled_back`, `partially_committed`, `forward_recovery` or `failed`), the context
rebuilt from the step results, each step's status, result, error and duration, the
failed step and the error.

A saga that fails after a [pivot](../orchestration/pivots-and-forward-recovery.md) ends in one of two
statuses ([the lifecycle contract](../../reference/saga-lifecycle.md)):

| Status | From | `ended` | Fields |
|---|---|---|---|
| `partially_committed` | `SagaPartiallyCommitted` | yes | `finished_at`, `duration_ms`, `failed_step`, `error`, `pivot_steps` (completion order), `kept_steps` (the pivots and their ancestors, execution order) |
| `forward_recovery` | `SagaStoppedForRecovery` | no | `stopped_at` (`finished_at` stays `None`), `duration_ms`, `failed_step`, `error`, `pivot_steps`, `recovery_reason` (`manual_intervention`, `retries_exhausted`, `handler_error` or `invalid_answer`), `recovery_attempts` |

`state.ended` is true for `completed`, `rolled_back`, `partially_committed` and
`failed`. `state.awaiting_recovery` is true for `forward_recovery`: the run stopped,
nothing was undone and the saga waits for a person, so it is open, not ended. A new
run under the same saga id starts over from `SagaStarted`. A resumed compensation
records no error type, so `error` is then only the message.

Streams recorded before these two events existed keep their reading: such a saga
shows `rolled_back` (it ended with `SagaRolledBack`) or `failed` (`SagaFailed`), and
snapshots saved before the new fields load with their defaults. `sagaz event-log`
shows the status and, for a stopped saga, the step it stopped at.

## Snapshots

Each time a saga's stream crosses a multiple of `snapshot_threshold` events, its
projection is saved as a snapshot. `load_projection` then reads the latest snapshot
plus the events after it, instead of the whole stream. Snapshots are derived data:
the events stay, and deleting the snapshots only makes loading slower.

## Guarantees

- **Order:** each saga's events are numbered by the log. Concurrent appends to one
  stream, such as parallel steps or several processes, never share a number.
- **Append-only:** sagaz never updates or deletes events.
- **Recording is the saga's record:** an event is written in the same log write as
  the state change it records, so the two cannot disagree; a write that fails stops
  the run ([When a write fails](../../reference/saga-log.md#when-a-write-fails)).
  Snapshots are derived: a failed snapshot is logged and counted, and the run goes on.
- **Tenants:** events and snapshots belong to the tenant the saga runs as
  (`Saga.run(tenant=...)`, ADR-020). Reads return the current tenant's events
  only. In PostgreSQL the log's tables use row-level security, so run the application
  with a role that is not a superuser.

## Metrics

| Metric | Labels |
|---|---|
| `sagaz_event_store_events_total` | `saga_name`, `event_type`, `outcome` (`appended`, `error`) |
| `sagaz_event_store_snapshots_total` | `saga_name`, `outcome` (`saved`, `error`) |

The Grafana dashboard shipped with the Kubernetes manifests has an "Event store"
panel with the event rate per saga.

## Limits

- Retention is up to you: the stream grows with every run. Archive or delete old
  streams with SQL if you must.
