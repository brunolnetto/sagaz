# Saga lifecycle

This page lists the statuses of a saga, the events that record them and the transitions
between them, for orchestrated sagas and for choreographed transactions. Two statuses
come from a failure after a [pivot](../concepts/pivots.md): `partially_committed` and
`forward_recovery`.

- [Forward recovery](forward-recovery.md) is the reference for a saga stopped in
  `forward_recovery`: resuming, resolving and compensating it.
- [Lifecycle statuses in reports](lifecycle-reports.md) says how the reports count the
  statuses, and how the log stores the pivot notice.
- [Pivots and forward recovery](../library/orchestration/pivots-and-forward-recovery.md)
  shows how to declare pivots and recovery handlers.

## The statuses

| Status | Ended | Meaning |
|---|---|---|
| `executing` | no | Steps run |
| `compensating` | no | A step failed; completed steps are being undone |
| `completed` | yes | Every step succeeded |
| `rolled_back` | yes | A step failed and every completed step was undone |
| `partially_committed` | yes | A step failed after a pivot completed. What could be undone was; the pivot and its ancestors stay done |
| `failed` | yes | A compensation failed too: some effects remain that should not |
| `forward_recovery` | **no** | A step failed and its forward recovery stopped, after a pivot or before one with `before_pivot=True`. Nothing was undone. The saga waits for a person, who resumes or resolves it, or compensates it when no pivot completed |

- **Ended** means the saga does not leave the status on its own. The saga log sets
  `ended_at` and writes the accumulated `context`. Reports count the saga as finished.
- **`partially_committed` is ended.** No transition leaves it, and it is not resumed
  ([why](forward-recovery.md#a-partially-committed-saga-is-not-resumed)). It still needs
  a person, because the work after the pivot was not done.
- **`forward_recovery` is open.** The run stopped and nothing runs, but the saga did not
  end. `ended_at` stays `NULL`. The `context` is written, because a resume needs it. The
  transaction row's `updated_at` is the time it stopped.
- **Leaving `forward_recovery`** takes one of three events: `SagaResumed`,
  `SagaResolved` or, for a stop before any pivot, `CompensationStarted` with
  `ordered_by`.
- **Precedence.** When several statuses apply, the first of these wins
  (`_failure_status()`):
  1. `forward_recovery`: nothing was compensated;
  2. `failed`: a compensation failed;
  3. `partially_committed`;
  4. `rolled_back`.

A `COMPENSATE_PIVOT` answer undoes the pivot too, so that saga ends `rolled_back`.

Both `partially_committed` and `forward_recovery` wait for a person. The commands of
[Listings](#listings) find them.

## Events

Four saga events record the two statuses and the ways out of `forward_recovery`. They are
in `sagaz/core/events.py`, next to the
[ADR-033](../architecture/adr/adr-033-event-sourcing-integration.md) events, and are
named like them: `Saga` and a past participle. A run records its outcome event once.

### `SagaPartiallyCommitted`

A step downstream of a completed pivot failed. The saga compensated what was reversible,
and every compensation that ran succeeded. The event is terminal: it is in
`TERMINAL_EVENTS`.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step whose failure started the compensation |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots that stay done, in completion order |
| `kept_steps` | `list[str]` | Every executed step left done: the pivots and their ancestors (tainted steps), in execution order |
| `duration_ms` | `float` | From the start of the run, as `SagaRolledBack.duration_ms` |

### `SagaStoppedForRecovery`

A step failed and its forward recovery stopped without compensating. The step was
downstream of a completed pivot, or before one with a handler declared
`before_pivot=True`. The event is not terminal.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step that needs a person (`_needs_forward_recovery`) |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots, in completion order |
| `reason` | `str` | Why recovery stopped: `manual_intervention` (the handler's answer), `retries_exhausted` (`RETRY` past `max_retries`), `handler_error` (the handler raised or timed out) or `invalid_answer` (not a `RecoveryAction`) |
| `attempts` | `int` | Times the step ran, retries included |
| `duration_ms` | `float` | From the start of the run |
| `reversible` | `bool` | No pivot completed before the step, so the saga can still be compensated |

The payloads hold JSON-safe values only, like every event's. `EVENT_VERSION` stays 1:
these are new event types, not a change to an existing one.

### `SagaResumed`

A person continued a saga stopped in `forward_recovery`, in the same run and under the
same saga id. The event is not terminal: the run then ends with one of the events above.
`resume_forward` records it ([Resuming](forward-recovery.md#resuming)).

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step the saga stopped at, which runs again (unless skipped) |
| `resumed_by` | `str` | Who decided: a person or a system, as the API is given it |
| `skipped_steps` | `list[str]` | The steps the person skips: they do not run, have no result and are not compensated |
| `context_update` | `dict` | Merged into the stored context before the steps run: the alternative they read. `{}` for a plain retry |
| `note` | `str` | Why, for the record. May be empty |

### `SagaResolved`

A person settled a saga stopped in `forward_recovery`, without running anything. The
event is terminal: it is in `TERMINAL_EVENTS`. `resolve` records it
([Resolving](forward-recovery.md#resolving)).

| Field | Type | Value |
|---|---|---|
| `resolution` | `str` | The status it ends in, one of `RESOLUTIONS`: `completed` or `partially_committed` |
| `resolved_by` | `str` | Who decided |
| `note` | `str` | Why, for the record. May be empty |
| `replayed_as` | `str` or `null` | The saga id of the [replay](../library/state/saga-replay.md) that did the remaining work, or `null` |

### Where they are registered

- **The event registry:** `_EVENT_TYPES` and `__all__` in `sagaz/core/events.py`, so
  `SagaEvent.from_dict` and `event_class()` know the four events. `RESOLUTIONS` lists the
  statuses a resolution may name.
- **The saga log's adapter** (`saga_log/event_store.py`): `_STATUS` maps the events to
  `partially_committed`, `forward_recovery` and, for `SagaResumed`, `executing`.
  `SagaResolved` sets the status its `resolution` names (`_status_of`).
- **Publications** (`sagaz/core/outbox/publication.py`): a `Publication` selects each of
  the four by its name, such as `"SagaResumed"`, with no step after a colon. The identity
  payload carries `error_type` when the event has one.
- **`migrate`** reads the four events in an old event stream. The transaction is
  `executing` after `SagaResumed`, and in the resolution's status after `SagaResolved`.
- **The schema registry** has no built-in lifecycle entries. `payload_schemas` is keyed
  by the public event type a `Publication` gives, and you supply it. The identity payload
  of the two outcome events holds these strings: `saga_id`, `saga_name`, `tenant_id`,
  `lifecycle_event`, `lifecycle_event_id`, `occurred_at` and `error_type`.
  `SagaResumed` and `SagaResolved` have no `error_type`. [The schema registry
  guide](../library/integrations/schema-registry.md#a-selected-lifecycle-event) has an
  example.

## Transitions: orchestrated sagas

The table holds for the projection of a saga's events and for the saga log's
`saga_transaction` row: the log's adapter derives the row's status from the event.

| From | Event | To | When |
|---|---|---|---|
| (none) | `SagaStarted` | `executing` | A run starts |
| `executing` | `SagaCompleted` | `completed` | Every step succeeded |
| `executing` | `CompensationStarted` | `compensating` | A step failed and the saga does not stop for forward recovery |
| `executing` | `SagaStoppedForRecovery` | `forward_recovery` | A step failed and its recovery stopped: after a pivot, or before one with `before_pivot=True` |
| `compensating` | `SagaRolledBack` | `rolled_back` | No completed pivot (or `COMPENSATE_PIVOT`), every compensation succeeded |
| `compensating` | `SagaPartiallyCommitted` | `partially_committed` | A completed pivot stays, every compensation that ran succeeded |
| `compensating` | `SagaFailed` | `failed` | A compensation failed |
| `forward_recovery` | `SagaResumed` | `executing` | A person resumes it: `resume_forward` continues the run |
| `forward_recovery` | `SagaResolved` | `completed`, `partially_committed` | A person settles it without running it: `resolve` |
| `forward_recovery` | `CompensationStarted` with `ordered_by` | `compensating` | A person has a saga stopped before any pivot compensated: `compensate_stopped` |
| `completed` | `CompensationStarted` | `compensating` | The saga is a node of a larger saga, which compensates it after it completed: `compensate_completed`. It ends `rolled_back`, `partially_committed` (a pivot stays) or `failed`, and listeners get `on_saga_failed` |

What the recorder writes:

- **`_record_outcome`** records `SagaPartiallyCommitted` for `PARTIALLY_COMMITTED` and
  `SagaStoppedForRecovery` for `FORWARD_RECOVERY`. The event follows
  `_failure_status()`, so the event and `SagaFailedError.status` always agree.
- **No `CompensationStarted` before `SagaStoppedForRecovery`.** A saga that compensated
  nothing does not pass through `compensating`.
- **`resume_compensation`** records `SagaPartiallyCommitted` when a resumed compensation
  of a saga with a completed pivot ends `PARTIALLY_COMMITTED`.
- **On the saga log**, `_change_status` treats `partially_committed` as ended, like
  `completed`, `rolled_back` and `failed`. `forward_recovery` writes the context and
  leaves `ended_at` `NULL`.

What the saga log's adapter enforces when a saga leaves `forward_recovery`:

- **Only from `forward_recovery`.** `SagaResumed`, `SagaResolved` and a
  `CompensationStarted` with `ordered_by` raise `NotAwaitingRecoveryError` for a
  transaction in any other status, or for no transaction. Nothing is written.
  `NotAwaitingRecoveryError` is a `ConcurrencyError`: the status change is
  version-checked, so one of two concurrent writers fails
  ([One operator wins](forward-recovery.md#one-operator-wins)).
- **`SagaResumed`** writes the stored context merged with `context_update`, and keeps it
  as the run's context, as `SagaStarted` does. The run's end writes that context, step
  results included, even in a process that did not record the stop. `ended_at` stays
  `NULL`.
- **`SagaResolved`** sets `ended_at` to the event's time and keeps the stored context. A
  `resolution` outside `RESOLUTIONS` raises `ValueError`.
- **A skipped step** gets no `saga_activity` row: `SagaResumed` records it.

The step chart ([ADR-040](../architecture/adr/adr-040-statechart-saga-lifecycle.md)) is
internal and not part of this contract. Its final states stay `rolled_back` and `failed`:
a partially committed chart ends in `rolled_back`, a stopped one in `failed`.

## Transitions: choreographed transactions

A choreographed handler that fails after a pivot can stop for forward recovery. Its
participant publishes the stop notice `choreography.stopped`, and the transaction waits
in `forward_recovery`. No lifecycle event drives the status: the tracker derives it from
the facts it has seen (`TransactionStatus._derive`). On the saga log, the tracker records
each change as a `TransactionStatusChanged` lifecycle entry, with the payload
`{"status": ..., "previous": ...}`. Choreographed transactions do not record
`SagaPartiallyCommitted`: the entry with `"status": "partially_committed"` is their
record.

| From | Fact | To |
|---|---|---|
| (none) | first event | `executing` |
| `executing` | a completion event | `completed` |
| `executing` | `choreography.compensate` | `compensating` |
| `compensating` | every expected participant reported, no pivot notice | `rolled_back` |
| `compensating` | every expected participant reported, a pivot notice seen | `partially_committed` |
| `compensating` | a report says a compensation failed | `failed` |
| `executing` | `choreography.stopped` | `forward_recovery` |
| `forward_recovery` | a completion event | `forward_recovery` |
| `forward_recovery` | `choreography.resumed` answers the open stop | `executing` |
| `forward_recovery` | `choreography.resumed` answers one of two open stops | `forward_recovery` |
| `forward_recovery` | `choreography.resumed` answers the open stop, a completion event seen | `completed` |
| `forward_recovery` | `choreography.resolved`, resolution `completed` | `completed` |
| `forward_recovery` | `choreography.resolved`, resolution `partially_committed` | `partially_committed` |
| `forward_recovery` | `choreography.resolved` for two open stops, resolutions differ | `partially_committed` |
| `forward_recovery` | `choreography.compensate` | `compensating` |

- The tracker can skip `compensating` when every report is already in. The entry then
  has `"previous": "executing"`.
- The status is a function of the facts, not of their order. A pivot notice that reaches
  the tracker after the last compensation report moves `rolled_back` to
  `partially_committed`. The log records that change as one more entry.
- `partially_committed` is ended for the tracker (`ENDED` in
  `sagaz/choreography/_status.py`), so the row's `ended_at` is set.

Where the two styles differ:

| | Orchestrated | Choreographed |
|---|---|---|
| Partially committed is recorded by | `SagaPartiallyCommitted` | `TransactionStatusChanged` to `partially_committed` |
| `forward_recovery` | yes | yes |
| Leaving `forward_recovery` | `SagaResumed`, `SagaResolved` | `choreography.resumed`, `choreography.resolved` |
| What stays done | the pivots and their ancestors, by step | the actions in the pivot notice's lineage, by participant |
| Status source | the event that ended the run | the facts the tracker has seen |

[Choreographed forward recovery](forward-recovery.md#choreographed-forward-recovery)
describes the stop, resume and resolve facts.

## Projections and listings

### The summary projection

`SagaSummaryProjection` applies the four events:

- **`SagaPartiallyCommitted`** sets `status = "partially_committed"`, `finished_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps` and `kept_steps`.
- **`SagaStoppedForRecovery`** sets `status = "forward_recovery"`, `stopped_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps`, `recovery_reason` and
  `recovery_attempts`. `finished_at` stays `None`, as the log's `ended_at` does.
- **`error`** is `"<error_type>: <error_message>"`, or only the message when `error_type`
  is empty (a resumed compensation). When both are empty, it keeps the error seen before.
- **`SagaResumed`** applies only from `forward_recovery`. It sets `status = "executing"`
  and `resumed_by`, increments `resumes` and merges `context_update` into `context`. It
  clears `stopped_at`, `failed_step`, `error` and the recovery fields. It puts the
  stopped step back to `pending`, and marks each step of `skipped_steps` `skipped`.
- **`SagaResolved`** applies only from `forward_recovery`, for a resolution in
  `RESOLUTIONS`. It sets `status` to the resolution, `finished_at`, `duration_ms` (from
  the start), `resolved_by`, `resolution_note` and `replayed_as`. A
  `partially_committed` resolution sets `kept_steps` to the completed steps.
- **Refused events.** `SagaResumed` or `SagaResolved` from another status, or a
  resolution this version does not know, leaves the projection as it was.
- **`ended`** is true for the ended statuses of [the table](#the-statuses), and
  **`awaiting_recovery`** for `forward_recovery`. `SagaStarted`, a new run under the same
  id, clears the fields above.

Readers of the projection:

- **`sagaz event-log`** prints the projection's status, and for `forward_recovery` the
  step it stopped at. Its event lines show `pivot_steps`, `reason` and `attempts`, a
  resume's skipped steps and who resumed, and a resolution's status and who resolved.
- **The asset monitor** (`sagaz monitor --ui gradio`) offers both statuses in its filter.
  Its transaction detail leaves the `choreography.pivoted` activity out of `steps`, as it
  does the `__transaction__` marker. It shows a pivot notice's kind as `pivot`, by the
  [read rule](lifecycle-reports.md#the-pivot-notice).

### Listings

The listings print, per saga, its id, name and tenant, the step that failed and when it
stopped:

- **Orchestrated:** `sagaz saga list --status <status> --saga-log-url ...` reads the
  orchestrated `saga_transaction` rows with that status. When it stopped is the row's
  `updated_at`. The failed step comes from the last `SagaPartiallyCommitted` or
  `SagaStoppedForRecovery`.
- **Choreographed:** `sagaz choreography list --status <status> --saga-log-url ...` reads
  the log's choreographed rows with that status. The failed participant is the tracker's
  `failure`, or the participant that stopped. When it stopped is the transaction's
  `ended_at`, else the row's `updated_at`.
- **Options:** both read one tenant (`--tenant`, default `default`), or every tenant with
  `--all-tenants`; each row names its tenant. They print a page (`--limit`, 50 by default,
  and `--offset`), as a table or, with `--json`, as a JSON list.

The gauge `sagaz_saga_needs_attention{saga_name, status}` counts the sagas that wait for
a person: see [Sagas that wait for a person](metrics.md#sagas-that-wait-for-a-person).

## Compatibility

Nothing already written is rewritten, reclassified or backfilled. Data written by 2.x,
including what `sagaz migrate unify` copies, reads as it was written.

Sagas that failed after a pivot before 2.6.1 read like this:

| Row | Written | Read as |
|---|---|---|
| A partially committed orchestrated saga, event-sourced or on the unified log | `CompensationStarted` … `SagaRolledBack`; the log row `rolled_back` | `rolled_back` |
| An orchestrated saga stopped for forward recovery, event-sourced or on the unified log | `CompensationStarted`, `SagaFailed`; the log row `failed` | `failed` |
| A choreographed pivot notice on the log | kind `business` | a pivot notice, by the read rule |
| A choreographed partially committed transaction | `TransactionStatusChanged` to `partially_committed` | `partially_committed` (it was always recorded; reports start counting it) |

- **No best-effort reclassification.** A stream cannot reliably tell a pivot that stayed
  done from a step without a compensation. Nor can it tell a stopped forward recovery
  from a failed compensation. A guess would make reports disagree with the log.
- **The `migrate` exception.** `sagaz migrate unify` gives a saga copied from the classic
  layout its transaction row from the classic record. When the saga was also
  event-sourced, its events come from the old stream. For a saga that failed after a
  pivot, the row says `partially_committed` or `forward_recovery`, while the stream ends
  `SagaRolledBack` or `SagaFailed`. The embedded reports read the row and the lakehouse
  reports read the events, so they disagree for such a saga. The row is right. The
  fixture `migrate_exception` in `tests/unit/core/_pre_720_rows.py` documents the case.
- **`reversible`** is absent from `SagaStoppedForRecovery` events written before 2.9.0.
  Those are all stops after a pivot.
- **Projection snapshots** saved before a field existed load with its default.
- **Older readers.** A reader older than 2.6.1 reads `SagaPartiallyCommitted` and
  `SagaStoppedForRecovery` as `UnrecognizedEvent`, and does not fail. A reader older than
  2.7.0 reads `SagaResumed` and `SagaResolved` the same way, and keeps the saga in
  `forward_recovery`. Upgrade the readers before the writers: projections,
  `sagaz event-log`, the listings and the analytics.
