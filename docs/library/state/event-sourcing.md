# Event-sourced sagas

This guide shows how to read the complete history of a saga run.

Every saga is event-sourced. The [saga log](unified-saga-log.md) appends every state
change of a run instead of overwriting one record: the start, each step's result or
failure, each compensation and the outcome. The saga's state is rebuilt from those
events. The history answers "what happened to this order, and when?", and serves as an
audit trail, for example for GDPR, HIPAA or PCI-DSS.

There is nothing to turn on: every saga that records on a saga log is event-sourced.
[ADR-033](../../architecture/adr/adr-033-event-sourcing-integration.md) explains the
view on the events, and [ADR-041](../../architecture/adr/adr-041-unified-saga-log.md)
the log.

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

## Know the events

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

Every event also has:

- an `event_id`;
- its `occurred_at` time, in UTC;
- its `sequence` in the saga's stream: 1, 2, 3, …;
- the `saga_name`, the `tenant_id` and an `event_version`.

Payloads are stored as JSON. Values without a JSON form, such as custom objects, are
stored as strings.

Running a saga again with the same `saga_id` (`allow_rerun=True`) appends to the same
stream. Its state then reflects the latest run, and `runs` counts the runs.

!!! warning "The stream keeps the context"
    `SagaStarted` stores the initial context and `StepExecuted` stores each step's
    result. Keep secrets out of the context, or
    [encrypt each tenant's data](../orchestration/multi-tenancy.md#encrypt-each-tenants-data)
    by wrapping the log in `EncryptedSagaLogStore`.

## Read a saga's history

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

`SagaSummaryProjection` holds:

- the status: `executing`, `compensating`, `completed`, `rolled_back`,
  `partially_committed`, `forward_recovery` or `failed`;
- the context, rebuilt from the step results;
- each step's status, result, error and duration;
- the failed step and the error.

A saga that fails after a [pivot](../orchestration/pivots-and-forward-recovery.md) ends
in one of two statuses. [The saga lifecycle](../../reference/saga-lifecycle.md) defines
them:

| Status | From | `ended` | Fields |
|---|---|---|---|
| `partially_committed` | `SagaPartiallyCommitted` | yes | `finished_at`, `duration_ms`, `failed_step`, `error`, `pivot_steps` (completion order), `kept_steps` (the pivots and their ancestors, execution order) |
| `forward_recovery` | `SagaStoppedForRecovery` | no | `stopped_at` (`finished_at` stays `None`), `duration_ms`, `failed_step`, `error`, `pivot_steps`, `recovery_reason` (`manual_intervention`, `retries_exhausted`, `handler_error` or `invalid_answer`), `recovery_attempts` |

`state.ended` is true for `completed`, `rolled_back`, `partially_committed` and
`failed`. `state.awaiting_recovery` is true for `forward_recovery`. The run stopped,
nothing was undone and the saga waits for a person, so it is open, not ended.

- A new run under the same saga id starts over from `SagaStarted`.
- A resumed compensation records no error type, so `error` is then only the message.
- `sagaz event-log` shows the status and, for a stopped saga, the step it stopped at.
- Older streams that end in `SagaRolledBack` or `SagaFailed` after a pivot keep that
  reading: see [Rows written before](../../reference/saga-lifecycle.md#rows-written-before).

## Load faster with snapshots

Each time a saga's stream crosses a multiple of `snapshot_threshold` events, its
projection is saved as a snapshot. `load_projection` then reads the latest snapshot and
the events after it, instead of the whole stream. Snapshots are derived data: the events
stay, and deleting the snapshots only makes loading slower.

## Guarantees

- **Order:** each saga's events are numbered by the log. Concurrent appends to one
  stream, such as parallel steps or several processes, never share a number.
- **Append-only:** sagaz never updates or deletes events.
- **The events are the saga's record.** An event is written in the same log write as
  the state change it records, so the two cannot disagree. A write that fails stops the
  run: see [When a write fails](../../reference/saga-log.md#when-a-write-fails).
- **Snapshots are derived.** A failed snapshot is logged and counted, and the run goes
  on.
- **Tenants:** events and snapshots belong to the tenant the saga runs as
  (`Saga.run(tenant=...)`). Reads return the current tenant's events only. In
  PostgreSQL the log's tables use row-level security, so run the application with a role
  that is not a superuser: see [multi-tenancy](../orchestration/multi-tenancy.md).

## Metrics

| Metric | Labels |
|---|---|
| `sagaz_event_store_events_total` | `saga_name`, `event_type`, `outcome` (`appended`, `error`) |
| `sagaz_event_store_snapshots_total` | `saga_name`, `outcome` (`saved`, `error`) |

The [metrics reference](../../reference/metrics.md) describes both. The Grafana
dashboard shipped with the Kubernetes manifests has an "Event store" panel with the
event rate per saga.

## Limits

- Retention is up to you: the stream grows with every run. Archive or delete old
  streams with SQL if you need to.
