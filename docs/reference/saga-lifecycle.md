# Saga lifecycle after a pivot

A saga that fails after a [pivot](../library/orchestration/pivots-and-forward-recovery.md) ends in one of
two statuses that #570 and #571 added: `partially_committed` or `forward_recovery`.
`SagaFailedError.status`, the classic stored state, listeners, metrics and the
choreography tracker report them. The event stream and the unified saga log record them
since #720, and the reports built on them count them since #722 (#673). This page is the
contract that closed the gap.

The issues that implement it are #720 (events, recorder and unified log), #721
(projections and status reporting), #722 (analytics: DuckDB, Flink SQL, Iceberg) and the
tests of #723 (transitions, migration and parity). All four have shipped, so this page
describes what sagaz does, except one deferred part: writing the `pivot` kind (one minor
release after #720, see [Upgrading](#upgrading)). #715 defines `SagaResumed` and
`SagaResolved` and the
[forward recovery model](#forward-recovery-resume-and-resolve): the stores, the projection
and `migrate` read them, and the unified log enforces their transitions. The epic #675
records them: `resume_forward` (#716, #717) and the operator API and CLI (#717, #835).

- #720: the events, the recorder, the unified log's statuses, the `pivot` kind with its
  read rule and migration, and `migrate`.
- #721: the summary projection, `sagaz event-log` and the asset monitor show both
  statuses.
- #722: the embedded (DuckDB), Flink SQL and Iceberg reports count both statuses, and
  leave the pivot notice out of the business events and of the steps.
- #723: tests generated from the transition tables below, on the memory, SQLite and
  PostgreSQL logs; the migration on an old schema; the old rows as fixtures; embedded and
  lakehouse parity, in the lakehouse release gates too; and the
  [execution guarantees](execution-guarantees.md#outcomes-after-a-pivot).

[Who implements what](#who-implements-what) maps each section to its issue. The `sagaz
saga list` and `sagaz choreography list` commands of #674 read the statuses defined here;
they and the waiting gauge have shipped.

## The statuses

| Status | Ended | Meaning |
|---|---|---|
| `executing` | no | Steps run |
| `compensating` | no | A step failed; completed steps are being undone |
| `completed` | yes | Every step succeeded |
| `rolled_back` | yes | A step failed and every completed step was undone |
| `partially_committed` | yes | A step failed after a pivot completed. What could be undone was; the pivot and its ancestors stay done |
| `failed` | yes | A compensation failed too: some effects remain that should not |
| `forward_recovery` | **no** | A step failed and its forward recovery stopped: after a pivot, or before one with a handler declared `before_pivot=True` (#974). Nothing was undone. The saga waits for a person, who resumes or resolves it, or compensates it when no pivot completed (for a choreography, see [Choreographed forward recovery](#choreographed-forward-recovery)) |

- **Ended** means the saga does not leave the status on its own. The unified log sets
  `ended_at` and writes the accumulated `context`; reports count it as finished.
- **`partially_committed` is ended.** Nothing in sagaz moves it again. It still needs a
  person, because the work after the pivot was not done, but no transition follows: it is
  not resumed forward either ([why](#a-partially-committed-saga-is-not-resumed)).
- **`forward_recovery` is open.** The run stopped; the saga did not end. `ended_at` stays
  `NULL`, the `context` is written (a person or a later resume needs it), and the time it
  stopped is the transaction row's `updated_at`. It is not in flight either: nothing runs.
  It leaves the status only through `SagaResumed`, `SagaResolved` (#715) or, for a stop
  before any pivot, `CompensationStarted` with `ordered_by` (#974).
- When more than one applies, the order is: `forward_recovery` (nothing was compensated),
  then `failed` (a compensation failed), then `partially_committed`, then `rolled_back`.
  This is `_failure_status()` today. A `COMPENSATE_PIVOT` answer undoes the pivot too, so
  the saga ends `rolled_back`.

Issue #674 lists both statuses as waiting for a person: `partially_committed` because the
work after the pivot was not done, `forward_recovery` because the saga itself waits.
`sagaz saga list --status partially_committed` (or `forward_recovery`) and `sagaz
choreography list --status partially_committed` find them; see
[Projections and listings](#projections-and-listings).

## Events

Four saga events join the ADR-033 events in `sagaz/core/events.py`. They are named like
the others: `Saga` and a past participle. A run that ends in one of the two statuses
records the matching event, once, where it recorded `SagaRolledBack` or `SagaFailed`
before #720. A saga stopped in `forward_recovery` leaves it with `SagaResumed` or
`SagaResolved` (#715), which #720 reserved.

### `SagaPartiallyCommitted`

The saga compensated what was reversible after a step failed downstream of a completed
pivot, and every compensation that ran succeeded. Terminal: it is in `TERMINAL_EVENTS`.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step whose failure started the compensation |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots that stay done, in completion order |
| `kept_steps` | `list[str]` | Every executed step left done: the pivots and their ancestors (tainted steps), in execution order |
| `duration_ms` | `float` | From the start of the run, as `SagaRolledBack.duration_ms` |

### `SagaStoppedForRecovery`

A step failed and its forward recovery stopped without compensating: downstream of a
completed pivot, or before one with a handler declared `before_pivot=True` (#974). Not
terminal: it is not in `TERMINAL_EVENTS`.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step that needs a person (`_needs_forward_recovery`) |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots, in completion order |
| `reason` | `str` | Why recovery stopped: `manual_intervention` (the handler's answer), `retries_exhausted` (`RETRY` past `max_retries`), `handler_error` (the handler raised or timed out) or `invalid_answer` (not a `RecoveryAction`) |
| `attempts` | `int` | Times the step ran, retries included |
| `duration_ms` | `float` | From the start of the run |
| `reversible` | `bool` | No pivot completed before the step: the saga can still be compensated (#974). Absent in events before 2.9, which are all stops after a pivot |

The payloads hold JSON-safe values only, like every event's. `EVENT_VERSION` stays 1: the
events are new types, not a change to an existing one. A reader older than #720 reads them
as `UnrecognizedEvent` and does not fail.

### `SagaResumed`

A saga stopped for forward recovery goes on, in the same run and under the same saga id
(#715). Not terminal: the run then ends with one of the events above. Recorded by
`resume_forward` (#716, #717); see [Resuming](#resuming).

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step the saga stopped at, which runs again (unless skipped) |
| `resumed_by` | `str` | Who decided: a person or a system, as the API is given it |
| `skipped_steps` | `list[str]` | The steps the person skips: they do not run, have no result and are not compensated |
| `context_update` | `dict` | Merged into the stored context before the steps run: the alternative they read. `{}` for a plain retry |
| `note` | `str` | Why, for the record. May be empty |

### `SagaResolved`

A person settled a saga stopped for forward recovery, without running anything (#715).
Terminal: it is in `TERMINAL_EVENTS`. Recorded by the operator API of #717 and #835; see
[Resolving](#resolving).

| Field | Type | Value |
|---|---|---|
| `resolution` | `str` | The status it ends in, one of `RESOLUTIONS`: `completed` or `partially_committed` |
| `resolved_by` | `str` | Who decided |
| `note` | `str` | Why, for the record. May be empty |
| `replayed_as` | `str` or `null` | The saga id of the [replay](../library/state/saga-replay.md) that did the remaining work, or `null` |

A reader older than #715 reads both as `UnrecognizedEvent` and leaves the saga where it
was (`forward_recovery`), as it does for any newer event; see
[Upgrading to the resume events](#upgrading-to-the-resume-events).

### Where they are registered

- **The event registry:** `_EVENT_TYPES` and `__all__` in `sagaz/core/events.py`, so
  `SagaEvent.from_dict` and `event_class()` know them; `SagaPartiallyCommitted` and
  `SagaResolved` also join `TERMINAL_EVENTS`, whose docstring becomes "event types that
  end a saga". `RESOLUTIONS` lists the statuses a resolution may name.
- **The unified log's adapter** (`saga_log/event_store.py`): `_STATUS` maps them to
  `partially_committed`, `forward_recovery` and, for `SagaResumed`, `executing`;
  `SagaResolved` sets the status its `resolution` names (`_status_of`). The adapter refuses
  a resume or a resolution of a transaction that is not in `forward_recovery`
  ([One operator wins](#one-operator-wins)).
- **Publications** (`sagaz/core/outbox/publication.py`): all four are saga events a
  `Publication` can select, as `"SagaPartiallyCommitted"`, `"SagaStoppedForRecovery"`,
  `"SagaResumed"` and `"SagaResolved"`, with no step after a colon. The identity payload
  carries `error_type`, as it does for any event that has one.
- **`migrate`** reads them in an old event stream: the transaction is `executing` after a
  `SagaResumed`, and in the resolution's status after a `SagaResolved`.
- **The schema registry** (`sagaz/integrations/schema_registry.py`) has no built-in
  lifecycle entries: `payload_schemas` is keyed by the *public* event type a
  `Publication` gives, and the user supplies it. There is nothing to add in code. The
  identity payload of the two outcome events is `saga_id`, `saga_name`, `tenant_id`,
  `lifecycle_event`, `lifecycle_event_id`, `occurred_at` and `error_type`, all strings
  (`SagaResumed` and `SagaResolved` have no `error_type`);
  `docs/library/integrations/schema-registry.md` gains an example for a selected lifecycle event.

## Transitions: orchestrated sagas

The same table holds for event-sourced sagas (the projection) and the unified log (the
`saga_transaction` row): the log's adapter derives the row's status from the event.

| From | Event | To | When |
|---|---|---|---|
| (none) | `SagaStarted` | `executing` | A run starts |
| `executing` | `SagaCompleted` | `completed` | Every step succeeded |
| `executing` | `CompensationStarted` | `compensating` | A step failed and the saga does not stop for forward recovery |
| `executing` | `SagaStoppedForRecovery` | `forward_recovery` | A step failed and its recovery stopped: after a pivot, or before one with `before_pivot=True` |
| `compensating` | `SagaRolledBack` | `rolled_back` | No completed pivot (or `COMPENSATE_PIVOT`), every compensation succeeded |
| `compensating` | `SagaPartiallyCommitted` | `partially_committed` | A completed pivot stays, every compensation that ran succeeded |
| `compensating` | `SagaFailed` | `failed` | A compensation failed |
| `forward_recovery` | `SagaResumed` | `executing` | A person resumes it: `resume_forward` continues the run (#716, #717) |
| `forward_recovery` | `SagaResolved` | `completed`, `partially_committed` | A person settles it without running it (#717, #835) |
| `forward_recovery` | `CompensationStarted` with `ordered_by` | `compensating` | A person has a saga stopped before any pivot compensated: `compensate_stopped` (#974) |
| `completed` | `CompensationStarted` | `compensating` | The whole the saga is a node of compensates after it completed: `compensate_completed` (#713). It then ends `rolled_back`, `partially_committed` (a pivot stays) or `failed`, and listeners get `on_saga_failed` |

What #720 changed in the recorder:

- **`_record_outcome`** records `SagaPartiallyCommitted` for `PARTIALLY_COMMITTED` and
  `SagaStoppedForRecovery` for `FORWARD_RECOVERY`, instead of `SagaRolledBack` and
  `SagaFailed`. The event follows `_failure_status()`, so the event and
  `SagaFailedError.status` always agree.
- **No `CompensationStarted` before `SagaStoppedForRecovery`.** It was recorded on
  every failure, so a saga that compensated nothing passed through `compensating`. The
  step chart already went from executing to its final state directly
  (`fail_unrecoverable`).
- **`resume_compensation`** records `SagaPartiallyCommitted` when a resumed compensation
  of a saga with a completed pivot ends `PARTIALLY_COMMITTED`, instead of `SagaRolledBack`.
- **On the unified log**, `partially_committed` joins `completed`, `rolled_back` and
  `failed` as ended in `_change_status`. `forward_recovery` writes the context and leaves
  `ended_at` `NULL`.

What #715 added to the unified log's adapter, for the writers to come:

- **Only from `forward_recovery`.** `SagaResumed`, `SagaResolved` and (#974) a
  `CompensationStarted` with `ordered_by` of a transaction in
  any other status (or of none) raise `NotAwaitingRecoveryError`, a `ConcurrencyError`,
  and write nothing. The version-checked status change makes one of two concurrent
  writers fail ([One operator wins](#one-operator-wins)).
- **`SagaResumed`** writes the stored context merged with `context_update`, and keeps it
  as the run's context, as `SagaStarted` does: the run's end writes it, step results
  included, even in a process that did not record the stop. `ended_at` stays `NULL`.
- **`SagaResolved`** sets `ended_at` to the event's time and keeps the stored context. A
  `resolution` outside `RESOLUTIONS` raises `ValueError`.
- No `saga_activity` row is written for a skipped step: the event records it.

The step chart's final states (ADR-040) keep `rolled_back` and `failed`: a partially
committed chart ends in `rolled_back` and a stopped one in `failed`. The chart is
internal and not part of this contract.

## Transitions: choreographed transactions

A choreographed handler that fails after a pivot can stop for forward recovery (#905): its
participant publishes the stop notice `choreography.stopped`, and the transaction waits in
`forward_recovery` (#906). There is no `SagaStoppedForRecovery`: the status is not driven by
lifecycle events. The tracker derives it from the facts it has seen (`TransactionStatus._derive`), and on
the unified log records each change as a `TransactionStatusChanged` lifecycle entry,
payload `{"status": ..., "previous": ...}`. Choreographed transactions do not record
`SagaPartiallyCommitted`; that entry, with `"status": "partially_committed"`, is their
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

- The tracker can skip `compensating` when every report is already in; the entry then has
  `"previous": "executing"`.
- The status is a function of the facts, not of their order. A pivot notice that reaches
  the tracker after the last compensation report moves `rolled_back` to
  `partially_committed`; the log records that change as one more entry.
- `partially_committed` is already ended for the tracker (`ENDED` in
  `sagaz/choreography/_status.py`), so the row's `ended_at` is set.

Where the two styles differ:

| | Orchestrated | Choreographed |
|---|---|---|
| Partially committed is recorded by | `SagaPartiallyCommitted` | `TransactionStatusChanged` to `partially_committed` |
| `forward_recovery` | yes | yes (#906) |
| Leaving `forward_recovery` | `SagaResumed`, `SagaResolved` | `choreography.resumed`, `choreography.resolved` (#907) |
| What stays done | the pivots and their ancestors, by step | the actions in the pivot notice's lineage, by participant |
| Status source | the event that ended the run | the facts the tracker has seen |

## Forward recovery: resume and resolve

A saga in `forward_recovery` waits for a person (#675). This section is the model the
writers implement: `resume_forward` and `pending_steps` (#716, #717), the operator API and
CLI (#717, #835). It holds for orchestrated sagas; [the last
subsection](#the-same-decisions-in-both-styles) gives a choreography (#665) the same
meanings.

### Same run, not a replay

A [replay](../library/state/saga-replay.md) is a new run under a new saga id: the original stays
as it was. A resume continues the original run:

| | Resume (`resume_forward`) | Replay (`SagaReplay`) |
|---|---|---|
| Saga id and stream | The same: `SagaResumed` is appended | New ones |
| Starts from | The stored state: the steps that completed stay done, their results in the context | A snapshot (`from_checkpoint`) |
| Needs | The saga's stored state and step configuration | Snapshots |
| The stopped saga | Leaves `forward_recovery` | Stays there, until resolved (`replayed_as` links the two) |
| `SagaStarted` | Not recorded: the run, its start time and its `runs` count are the same | Recorded for the new run |

### Resuming

`SagaResumed` moves the saga to `executing`. Then:

- **What runs:** the pending steps, which `pending_steps(saga_id)` lists without running
  them: the step it stopped at, and every step that had not completed, in the order of the
  step configuration. A step that completed does not run again.
- **The context** is the one stored at the stop, which holds the results of the completed
  steps, with `context_update` merged over it (a shallow merge: a key replaces a key). The
  update is recorded in the event, so the history tells what the person changed.
- **Forward recovery applies again.** The failed step's `@forward_recovery` handler is
  asked if it fails again, with a full `max_retries` budget: the person's decision starts
  a new attempt. The run may stop again (another `SagaStoppedForRecovery`, whose
  `attempts` count the runs since the resume), and be resumed again; there is no limit.
- **The end:** `SagaCompleted`, `SagaPartiallyCommitted` (no handler, or a step after
  another pivot), `SagaRolledBack` (`COMPENSATE_PIVOT`) or `SagaFailed`, as for any run.
  Their `duration_ms` count from the run's start, the wait for a person included.
- **The status leaves `forward_recovery` first:** `SagaResumed` is recorded before a step
  runs. A process that stops after it leaves an `executing` saga whose last lifecycle event
  is `SagaResumed`; `continue_resumed(saga_id)` picks it up after a restart ([Rebuilding the
  run](#rebuilding-the-run)).

What a person decides, with the handler's answer of the same meaning (#570):

| The person | `resume_forward` | The handler's `RecoveryAction` |
|---|---|---|
| Retries | `resume_forward(saga_id)`: the failed step runs again | `RETRY` |
| Retries with an alternative | `resume_forward(saga_id, context={"carrier": "backup"})`: the step reads the alternative from the context | `RETRY_WITH_ALTERNATE`, after setting `ctx["carrier"]` |
| Skips | `resume_forward(saga_id, skip=["ship"], context={...})`: `ship` does not run, the steps after it do | `SKIP` |
| Waits | Does nothing: the saga stays in `forward_recovery` | `MANUAL_INTERVENTION` |
| Settles it | `SagaResolved` ([Resolving](#resolving)) | none |
| Undoes the pivot | Not offered: see below | `COMPENSATE_PIVOT` |

- **The alternative is data, not code.** There is no separate "alternate" argument: a
  step chooses its alternative from the context, as it does after a handler's
  `RETRY_WITH_ALTERNATE`. So a person and a handler retry the same way.
- **A skipped step** does not run, has no result and is not compensated if the saga is
  compensated later, as after a handler's `SKIP`. The steps that depend on it run:
  `context_update` gives them what it would have. Its #569 idempotency key is not claimed.
  The projection shows it as `skipped` (a handler's `SKIP` leaves the step `failed`: it
  ran, and failed); the event's `skipped_steps` records it, with no step event.
- **What may be skipped:** pending steps downstream of a completed pivot, the stopped
  step among them. A completed step cannot be skipped (it is done), and neither can a
  step that no completed pivot precedes: it can still be rolled back, so skipping it is
  not forward recovery. The API refuses such a `skip` before it records anything.
- **Undoing the pivot** is not a resume. sagaz does not compensate a saga that a person
  moved forward, as it does not undo one whose handler stopped; a person who undid the
  pivot outside sagaz resolves the saga with a note.

### Rebuilding the run

The engine (#716) rebuilds a resumed run from what the stopped run stored, and from the
saga's step configuration: the code of the steps is the saga class's, their stored
state is the run's.

| | Unified saga log | Classic saga storage |
|---|---|---|
| Status | The `saga_transaction` row | The record's `status` |
| Context | The row's context (the initial context and the step results) | The record's `context` |
| Completed steps | Activities `completed` | Step records `completed` |
| The stopped step | `SagaStoppedForRecovery.failed_step` | `metadata.forward_recovery.failed_step` |
| Skipped by a person | `skipped_steps` of every `SagaResumed` since the run started | Step records `skipped` |
| Skipped by a handler | Activities `failed` with a `StepSkippedError` | `metadata.handler_skipped` |
| A resume under way | `executing`, and the last saga-level event is `SagaResumed` | `executing`, and `metadata.resumed` |

With the unified layout the log is the authority, whatever the classic storage holds;
otherwise the classic storage (`SagaConfig.storage`) is, and an ADR-033 event store
records the events after it.

- **The pending steps** are the steps that did not complete, were not skipped by a person
  and were not skipped by their handler, in the order of the step configuration. A step
  its handler skipped failed and was passed over: the handler decided, and a resume does
  not run it again.
- **The completed steps** are taken as done, as a replay adopts them: their results are
  in the context, a completed pivot taints its ancestors again, and a resumed run that
  compensates (no handler, or `COMPENSATE_PIVOT`) undoes them as the first run would
  have. On the step chart they are adopted into a new chart.
- **Durations** count from the stored start: on the unified log the row's `started_at`,
  on the classic storage the first step record's time.
- **A restart:** a saga left `executing` after `SagaResumed` is continued from the same
  state by `Saga.continue_resumed(saga_id)` (#718), without a second `SagaResumed`.
  Nothing calls it by itself: the restarted process, or a person, calls it for each saga
  that `sagaz saga list --status executing` shows with a resume under way. Its context is the stored one plus the results
  of the steps that completed since the resume (the `StepExecuted` events after it, on
  the log), and the log writes the whole context when the run ends. A step that was
  running when the process stopped runs again; with an idempotency key it fails with
  `StepInDoubtError` instead, as below. The decision's `context_update` and `skip` hold
  after the restart: they are in the stored context and step records, or the event.
- **Not exclusive:** two `continue_resumed` of the same saga at once both run its pending
  steps. Call it from one place, as one restarted process does.
- **A key in doubt** is a failure inside forward recovery: the step's handler is asked,
  as for any failure, so the saga normally stops again.

### Resolving

`SagaResolved` ends the saga in the status its `resolution` names, without running a step:

- `completed`: the remaining work was done, outside sagaz or by a replay that completed
  (`replayed_as`, its saga id). The pivot's effects and the work after them are in place.
- `partially_committed`: the remaining work is left undone. Nothing was compensated, so
  every step that completed stays done (the projection's `kept_steps`).

`ended_at` is the resolution's time; reports that count a duration for the status count it
from the start, the wait included. A replay is not checked: `replayed_as` is recorded as
given.

What a resolution writes on each layout (#717, #835):

- **The unified saga log:** `SagaResolved` and the row's status, in one version-checked
  `LogWrite`; the row gets `ended_at` and keeps its context. A classic record kept beside
  the log (`SagaConfig.storage` with the unified layout) follows, if it still waits.
- **The classic saga storage:** the record moves to the resolution's status, with its
  steps and context as they were and the decision in `metadata.resolved` (`resolution`,
  `resolved_by`, `note`, `replayed_as`, `resolved_at`). An ADR-033 event store records
  `SagaResolved` after it.

A resolution runs no step and notifies no listener: nothing ran.

### The operator API

`sagaz.Saga` has the three entry points (#717, #835). They wrap the engine's
([Rebuilding the run](#rebuilding-the-run)):

```python
saga = OrderSaga(config=config)  # the saga's class and configuration: its storage

await saga.pending_steps("order-42")            # ["ship", "notify"]: nothing runs
await saga.resume_forward(
    "order-42",
    context={"carrier": "backup"},                  # the alternative the steps read
    skip=["gift_wrap"],                             # pending steps that do not run
    resumed_by="alice",
    note="the truck broke down",
)
await saga.resolve(
    "order-43",
    resolution="completed",                         # or "partially_committed"
    resolved_by="bob",
    note="shipped by hand",
    replayed_as=None,                               # the replay's saga id, if one did it
)
```

- **`resume_forward(saga_id, *, skip=(), context=None, resumed_by="", note="", tenant=None)`**
  returns the final context, as `run` does, or raises `SagaFailedError` if the resumed
  run fails or stops again. A single step name is accepted as `skip="ship"`.
- **`pending_steps(saga_id, *, tenant=None)`** returns the step names, in execution order.
- **`continue_resumed(saga_id, *, tenant=None)`** (#718) goes on with a resumed run whose
  process stopped before it ended, and returns the final context, as `resume_forward`
  does. It refuses, with `NotAwaitingRecoveryError`, a saga that is not `executing` after
  `SagaResumed` ([Rebuilding the run](#rebuilding-the-run)).
- **`resolve(saga_id, *, resolution, resolved_by, note="", replayed_as=None, tenant=None)`**
  returns the `SagaResolved` it recorded.
- **`compensate_stopped(saga_id, *, ordered_by, note="", tenant=None)`** (#974) undoes a
  saga stopped before any pivot ([Compensating a stopped saga](#compensating-a-stopped-saga))
  and returns its final status, `ROLLED_BACK` or `FAILED`. It refuses, with `ValueError`,
  a saga with a completed pivot and an empty `ordered_by`.
- **Refusals:** `NotAwaitingRecoveryError` when the saga is not in `forward_recovery`, or
  another operator decided first (on the unified log, a loser that read the status before
  the winner wrote it gets `ConcurrencyError`, its parent);
  `ValueError` for an unknown saga, a `skip` that is not allowed, a `context` that changes
  `saga_id` or `tenant_id`, or a `resolution` outside `RESOLUTIONS`. Nothing is recorded
  or run.
- **The tenant:** each runs in the ambient tenant scope, or as `tenant=` (a
  `TenantContext` or a tenant id, resolved through `SagaConfig.tenant_registry`). A
  resume runs steps, so the tenant's quotas apply to it, as to `run`.

The CLI, next to `sagaz saga list --status forward_recovery`:

```bash
sagaz saga pending order-42 --saga shop.sagas:OrderSaga
sagaz saga resume order-42 --saga shop.sagas:OrderSaga \
    --context '{"carrier": "backup"}' --skip gift_wrap --by alice --note "truck broke down"
sagaz saga resolve order-43 --resolution completed --by bob --note "shipped by hand" \
    --storage-url postgresql://app@db/orders     # or --saga-log-url, or --saga
sagaz saga compensate order-44 --saga shop.sagas:OrderSaga --by carol --note "customer left"
```

`compensate` runs the saga's compensations, so it takes `--saga`. `sagaz saga list` shows
`UNDOABLE` `yes` for a saga stopped before any pivot, and `sagaz saga show` says which
decisions a stopped saga allows.

`pending` and `resume` run the saga's code, so `--saga module:attr` names its class
(built with no arguments), an instance, or a factory that returns one; its configuration
gives the storage. `resolve` runs no code: `--storage-url` or `--saga-log-url` is enough,
and `--saga` uses the saga's configured stores (an ADR-033 event store among them). Each
takes `--tenant`. A refusal exits with status 1 and says why.

### Compensating a stopped saga

`@forward_recovery(step, before_pivot=True)` asks the handler for a step that fails when no
pivot completed before it, too (#974). Before a pivot, a failed step otherwise rolls the
saga back; with the opt-in the handler can stop it instead, for an input a person can fix,
such as a wrong postal code. The stop is the same (`SagaStoppedForRecovery`, status
`forward_recovery`), with `reversible` true. The saga can still be undone, so a person has
three choices:

| Choice | API | What runs |
|---|---|---|
| Resume, with corrected values | `resume_forward(saga_id, context=...)` | The stopped step and the steps after it |
| Resolve | `resolve(saga_id, resolution=...)` | Nothing |
| Compensate now | `compensate_stopped(saga_id, ordered_by=...)` | The compensations of the completed steps, as when a run fails |

- **What the handler may answer before a pivot:** `RETRY`, `RETRY_WITH_ALTERNATE` and
  `MANUAL_INTERVENTION`. `SKIP` and `COMPENSATE_PIVOT` only make sense once a pivot
  completed: the saga stops, with `reason` `invalid_answer`. `resume_forward(skip=)`
  refuses such a step too ("no completed pivot precedes it").
- **Compensating:** `CompensationStarted`, with `ordered_by` and `note`, is recorded first
  and is the decision: on the unified log it is accepted only from `forward_recovery`, and
  on the classic storage the decision is claimed first, so one of a resume, a resolution
  and a compensation wins ([One operator wins](#one-operator-wins)). The saga is stored
  `compensating`, then compensated as a failed run is; the run ends `rolled_back`, or
  `failed` if a compensation failed. A process that stops meanwhile leaves a
  `compensating` saga: `resume_compensation` or a `RecoveryWorker` finishes it.
- **The wait:** while a saga waits, the effects of its completed steps stay in place
  (reserved stock, held funds). `@forward_recovery(..., before_pivot=True, max_wait=3600)`
  bounds the wait: a `RecoveryWorker` compensates a saga whose stop is older, with
  `ordered_by` the worker's id. Without a worker running, or without `max_wait`, the saga
  waits until a person decides. `max_wait` needs `before_pivot=True`: a stop after a pivot
  cannot be undone.
- **After a pivot**, nothing changes: `compensate_stopped` refuses the saga. The handler's
  `COMPENSATE_PIVOT` remains the way to undo a pivot.
- **Choreography:** a choreographed saga already has `choreography.compensate`; the opt-in
  is for orchestration.

### A partially committed saga is not resumed

**Decision:** `resume_forward` refuses a `partially_committed` saga; the transition table
has no row out of it. Its remaining work is done by a replay, under a new saga id.

- **It is ended.** Every reader relies on an ended status not changing: `ended_at`, the
  `TERMINAL_EVENTS`, the report durations, the waiting gauge and the listings. Reopening
  one would make "ended" mean "ended for now" in all of them.
- **Its steps after the pivot were compensated.** Running them forward again is not the
  continuation of the run but a new attempt at its outcome: the compensations undid their
  effects and released their #569 keys, so they run again with new effects. That is what a
  replay is, with a new id and its own history.
- **A choreography cannot do it either:** a participant forgets what a compensation undid
  (#571), so nothing could tell which actions to run again.

The record stays in `sagaz saga list --status partially_committed` until a person deletes
it, as before.

### One operator wins

Two people may resume or resolve the same stopped saga at once. Exactly one succeeds;
the other gets an error, and nothing of theirs is recorded or run.

- **The unified log** enforces it. The adapter accepts `SagaResumed` and `SagaResolved`
  only for a transaction in `forward_recovery`, and its status change is version-checked
  in the same atomic `LogWrite` as the event. The loser either reads the status after the
  winner's write, and gets `NotAwaitingRecoveryError`, or read it before and loses the
  version check, with `ConcurrencyError` (its parent). Either way, the loser wrote nothing.
- **The classic saga storage** has no compare-and-set on a status. #717 claims the
  decision there with an atomic insert, as the #569 step keys do (`create_saga_state` of a
  reserved record), keyed by the saga id and the stop it answers, so the next stop of the
  same saga can be resumed again. The stop is the `stop_id` the engine writes in
  `metadata.forward_recovery` when the run stops (a record without one has one claim,
  for its stopped step). After the insert the record is read again: a claim taken on a
  stale read (the stop was already decided, or the saga stopped again) is given back and
  refused. A claim whose request then recorded nothing (a refused `skip`, a store that
  failed) is given back too, so a corrected request can win it. A won claim stays, as a
  record named `__sagaz_recovery_claims__`, which listings and maintenance leave out.
- **A claim has a lease** (#915): it holds for `SagaConfig.recovery_claim_lease` seconds
  after it was taken (60 by default; `SAGAZ_RECOVERY_CLAIM_LEASE` or
  `execution.recovery_claim_lease` in `sagaz.yaml`), and the expiry is stored in the
  claim. The lease only has to cover the time from the claim to the recorded decision
  (`SagaResumed` and the record back to `executing`, or the record moved to the
  resolution), not the steps a resume then runs. While it holds, a second request is
  refused with the holder and the expiry, as in `another operator (alice, resume
  decision) holds the claim on this stop until 2026-12-14T10:01:00+00:00`; the CLI prints
  that message. A claim written before leases holds for the requester's lease after its
  `claimed_at`.
- **A claim whose holder died is taken over.** A process that dies after winning the
  claim and before recording leaves the saga in `forward_recovery`, on the same stop.
  Once the lease expired, the next request takes the claim over. The claims of a stop are
  numbered: a request tries generation 0, and one it finds expired makes it try the next,
  so a takeover of generation *n* is the atomic insert of generation *n + 1* and exactly
  one of two concurrent takeovers wins it, with no compare-and-delete. A stop that was
  decided is never taken over: the request reads that the saga no longer waits on it and
  is refused, as above. While the stop is open no claim is deleted (one given back is
  marked released), so the numbering has no gap a request could win again; once the
  decision is recorded, its winner deletes the older generations.
- **Fencing.** Right before recording, the holder checks that its lease still holds and
  that no newer generation exists; otherwise it records nothing and is refused. The
  window that remains: a holder that passes this check and then stalls past the rest of
  its lease before its write lands, while another request takes over and records too.
  Keep the lease well above the time from claim to decision, including a store's slowest
  write, and the operators' clocks within a small fraction of it: a clock ahead by more
  than the lease sees a live claim as expired.
- **An ADR-033 event store** is a history, not the authority: it records what the claim
  decided, after it.
- The claim comes first; nothing runs before it is won. A decision is not queued or
  merged with the other: the loser reads the new status and decides again.

### Idempotency

A resume runs a step again, so it relies on what protects a step that ran before:

- **A completed step** is not run again: the stored state says it completed.
- **The stopped step raised**, so its effect is taken as not done, as compensation does,
  and as #569 does by releasing its key when it raised. It runs again.
- **A step with an idempotency key (#569)** whose key completed (its effect happened, its
  result was lost) does not run: its stored result goes into the context.
- **Where keys live:** in `SagaConfig.storage`, on either layout. A unified-layout saga
  with no `SagaConfig.storage` keeps them in its process's memory, so after a restart a
  step that was running runs again instead of failing in doubt.
- **A key claimed and not completed** (a run stopped inside the step) fails the step with
  `StepInDoubtError`, without running it. Forward recovery handles that failure like any
  other, so the saga normally stops again; a person checks, calls `release_step_key()`,
  and resumes.
- **The decision itself** is recorded once: a second resume of the same stop is refused
  ([One operator wins](#one-operator-wins)), so a retried request does not run the steps
  twice.

### The same decisions in both styles

Issue #665 gives a choreography forward recovery with the same answers; the recovery
handlers and their decisions (#905), the stop notice (#906), resuming and resolving (#907)
and the operator API and CLI (#908) are implemented. A participant
sees only its own handler, so its recovery handler decides for that handler; the meanings
are the same:

| Decision | Orchestrated (#570, #675) | Choreographed (#665) |
|---|---|---|
| `RETRY` | The step runs again | The participant runs its handler again on the same event |
| `RETRY_WITH_ALTERNATE` | The step runs again and reads the alternative from the context | The recovery handler returns `(RecoveryAction.RETRY_WITH_ALTERNATE, data)`, since there is no shared context; the handler runs again on the event with that `data` merged over its `data`; the event in the log is not changed |
| `SKIP` | The step has no result and no compensation; the steps after it run with what the context gives | The event is handled as done, with no compensation; the chain goes on with what the recovery handler emits (nothing, if it emits nothing) |
| `MANUAL_INTERVENTION` | `SagaStoppedForRecovery`, `forward_recovery` | No `choreography.compensate`; the stop notice `choreography.stopped` moves the tracker to `forward_recovery` |
| `COMPENSATE_PIVOT` | Everything is undone, `rolled_back` | Not supported: participants forget what a pivot committed (#571). Handled as an unusable answer: the participant stops |
| A person resumes | `SagaResumed` | A `choreography.resume` request for one stop; the stopped participant claims the stop, publishes `choreography.resumed` and runs its handler again on the event it failed |
| A person resolves | `SagaResolved` | A `choreography.resolve` request for the transaction; each stopped participant claims its open stops and publishes `choreography.resolved` for each, with the fields of `SagaResolved` |

The choreographed side is designed in
[ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md); what its facts mean
is in [Choreographed forward recovery](#choreographed-forward-recovery).
One operator wins there too, but by a claim in the stopped participant's state, not by the
tracker's record: the classic tracker record has no version.

### What the writers do

| Issue | Writes |
|---|---|
| #716 | `resume_forward` in the engine: the pending steps from the stored state and step configuration, the context, `SagaResumed` before the first step, the classic record back to `executing`; an `executing` saga whose last event is `SagaResumed` picked up after a restart ([Rebuilding the run](#rebuilding-the-run)). Internal entry points, which #717 wraps: `Saga._resume_forward`, `Saga._pending_steps`, `Saga._continue_resumed` |
| #717 | The public `Saga.resume_forward(saga_id, *, skip=, context=, resumed_by=, note=, tenant=)` and `Saga.pending_steps(saga_id, *, tenant=)`, wrapping the engine's; the claim on the classic storage, keyed by the `stop_id` the engine now writes at a stop; `NotAwaitingRecoveryError` for a saga that is not stopped ([The operator API](#the-operator-api)) |
| #717, #835 | Resolving: `Saga.resolve(saga_id, *, resolution, resolved_by, note=, replayed_as=, tenant=)`, recording `SagaResolved` and moving the saga on both layouts; the CLI `sagaz saga pending`, `resume` and `resolve`, next to #674's `sagaz saga list` |
| #718 | `Saga.continue_resumed(saga_id, *, tenant=)`, the public pickup of a resumed run after a restart; tests that kill real processes at each point of a resume, on both layouts, on SQLite and PostgreSQL (`tests/unit/core/test_forward_resume_processes.py`) |
| #915 | The claim's lease (`SagaConfig.recovery_claim_lease`), its takeover by numbered generations, and the fencing before the decision is recorded ([One operator wins](#one-operator-wins)) |

### Upgrading to the resume events

Readers first, as for the `pivot` kind: #715 reads `SagaResumed` and `SagaResolved`, and
the operator API of #717 and #835 writes them. A reader older than #715, given a stream
with them, reads them as `UnrecognizedEvent` and keeps the saga in `forward_recovery`, so
the release that writes them (#716, #717) says, in its changelog, to upgrade the readers
first: projections, `sagaz event-log`, the listings and the analytics. The embedded reports read
the unified log's row, which the adapter keeps right. The Flink SQL and Iceberg summaries
read the events: they map `SagaResumed` to `executing` and `SagaResolved` to its
`resolution`, and count either only after `SagaStoppedForRecovery`, as the projection does
(#873). Before that release they kept a resumed or resolved saga in `forward_recovery`.

## Choreographed forward recovery

Designed in [ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md) for
#665. Its transitions are with the others, in
[Transitions: choreographed transactions](#transitions-choreographed-transactions).

- **The facts are published by the stopped participant**, not by the operator: a person
  publishes a request (`choreography.resume`, `choreography.resolve`), the participant
  claims the stop in its state, and only the winner publishes the fact. A request that
  loses gets `choreography.recovery_refused` and moves nothing. A request is made with
  `ChoreographyEngine.resume()` and `resolve()`, or `sagaz choreography resume` and
  `resolve` (#908).
- **`choreography.stopped`** is published only for a failure downstream of a completed
  pivot: the participant has recorded a `choreography.pivoted` notice whose last lineage
  hop is in the failed event's lineage. Before a pivot, a failure compensates, as today.
- **A resume answers one stop, a resolution the transaction.** With two open stops, a
  resume of one leaves the transaction in `forward_recovery`. A `choreography.resolve`
  names no stop: every stopped participant answers each of its open stops with it, one
  `choreography.resolved` per stop. Two racing resolutions that win different stops with
  different resolutions end the transaction `partially_committed`; the log may record
  `completed` first, from the one seen first.
- **The stop takes precedence over a completion.** A completion event from another branch
  while a stop is open is recorded, and the transaction stays in `forward_recovery`; once
  the stop is resumed, the recorded completion makes it `completed`.
- **A stop suspends the deadline.** The owner of the transaction's deadline suspends it on
  the stop notice and resumes it, with the budget that remained, when the last open stop
  is resumed; a resolution ends it. Lateness is not judged again on a resume: the rerun is
  not a new delivery.
- **The status stays a function of the facts.** In order of precedence: a
  `choreography.compensate` (the compensation statuses), a resolution, a stop without an
  answer (`forward_recovery`), a completion event (`completed`), else `executing`. So a
  compensation that arrives while a participant is stopped, for example from a deadline
  that expired before its owner received the stop, wins: the transaction ends
  `partially_committed` (or `failed`), and the stop can no longer be resumed.
- **`forward_recovery` is not ended:** `ENDED` does not change, `ended_at` stays `NULL`,
  and the changes are recorded as `TransactionStatusChanged` entries like the others. A
  choreographed transaction in `forward_recovery` counts in `sagaz_saga_needs_attention`,
  under the saga name `choreography`, as an orchestrated saga does.
- **The new events are of the log kind `recovery`:** v2.7.0 reads it and kept writing
  `business`; v2.8.0 writes it (#910), as for the `pivot` kind ([Upgrading](#upgrading)).
  Rows written as `business` before still read as recovery events. The
  read rule, the constant (`saga_log._model.RECOVERY_KIND`, `EventKind.RECOVERY`,
  `LogEvent.is_recovery_event`) and the [migration](#the-postgresql-migration) are in
  (#904), with the participant state's stops, the claim on their answer and the deadline
  suspension. `choreography.stopped` is published since #906, the other five since #907.
- **The recovery handlers and their actions are in (#905):** `@forward_recovery` and
  `on(..., recover=)`, asked after a recorded pivot only. `RETRY`, the alternate and
  `SKIP` are carried out by the failing participant in the same delivery, and
  `MANUAL_INTERVENTION` or an unusable answer records a stop and compensates nothing.
  The stop and its notice are one write on the unified log (#906); on the other states the
  stop is recorded first, and a redelivery of the failed event publishes the notice again.

The payloads of the six events are in the ADR. `choreography.stopped` carries the fields
of `SagaStoppedForRecovery` (`failed_step` as `failed_event_type` and `failed_event_id`,
`pivot_steps` as `pivots`), `choreography.resumed` those of `SagaResumed`
(`context_update` as `data_update`, `skipped_steps` as `skipped`) and
`choreography.resolved` those of `SagaResolved`.

## The pivot notice

`choreography.pivoted` is a control event, like `choreography.compensate`. It is
written to the log as kind `business` (`choreography_kind` in `saga_log/_model.py`, used
by `choreography/state/unified.py` and `migrate.py`), so the log's `kind` column calls it
a business event. Each participant
also records it as an activity: `commit()` stores it with `record_action`, and `split()`
reads it back, so a compensation knows from its `lineage` what stays done.

**Decision: a new log event kind, `pivot` (option a), with a read rule that classifies by
event type.**

- **Writers** give `choreography.pivoted` the kind `pivot`: `EventKind.PIVOT = "pivot"`,
  in `to_log_event` and in `migrate`, one minor release after #720 (see
  [Upgrading](#upgrading)). The kind they write is one constant,
  `saga_log._model.PIVOT_NOTICE_KIND`, `EventKind.BUSINESS` in #720's release.
- **Readers** classify by event type, whatever the stored kind: an entry whose
  `event_type` is `choreography.pivoted` is a pivot notice (`LogEvent.is_pivot_notice`;
  `LogEvent.classified_kind` is `pivot` for it, `kind` otherwise; shipped in #720). Rows written before the
  change say `business`; the rule covers them without a rewrite, and covers a log that
  writers of two versions share during an upgrade.
- **Reports** count only kind `business` as business events: the analytics `_kind` maps
  `choreography.pivoted` to `pivot`, so `CHOREOGRAPHY_PARTICIPANTS.events_emitted` and
  `CHOREOGRAPHY_HOP_LATENCY` leave it out. The tracker already leaves it out of
  `participants`.

Why a kind rather than only a rule: `kind` is the column every reader filters on (the
Flink SQL, the Iceberg metrics, the analytics tables, the visualization). A rule alone
would have to be repeated in each of them for good; with a kind, the rule is needed only
for rows written before the change. The migration that allows the kind is safe (below).

### The PostgreSQL migration

The `CHECK` on `saga_log_event.kind` is declared inline, so PostgreSQL named it
`saga_log_event_kind_check`. The schema changes in two places:

1. The `CREATE TABLE` lists `'pivot'`, so a new database gets the new constraint.
2. After it, a `DO` block replaces the constraint of an existing table when it does not
   allow `recovery`, the kind of a choreography's forward recovery events (#665, added by
   #904 the same way; a check that allows `recovery` allows `pivot` too):

```sql
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%kind%'
          AND pg_get_constraintdef(oid) NOT LIKE '%recovery%'
    LOOP
        EXECUTE format('ALTER TABLE saga_log_event DROP CONSTRAINT %I', c.conname);
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND conname = 'saga_log_event_kind_check'
    ) THEN
        ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check
            CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot',
                       'recovery'))
            NOT VALID;
    END IF;
END $$;
```

- **Idempotent:** on a table whose constraint allows `recovery` (new, or already migrated)
  it finds nothing to drop and the constraint exists, so it does nothing.
- **Version-tolerant:** it finds the old constraint by what it checks, not by its name,
  so a constraint that PostgreSQL or an operator named otherwise is replaced too.
- **Atomic and serialized:** `apply_schema` runs the saga log's DDL in one transaction,
  under its per-component advisory lock, and only when the DDL's hash changed. There is
  no moment without a check, and two processes opening the log do not both migrate.
- **No table scan:** dropping the constraint and adding it `NOT VALID` take a brief
  `ACCESS EXCLUSIVE` lock and read no rows. `NOT VALID` checks every row written from
  then on; the rows already there passed the old constraint, whose values are a subset
  of the new one, so they need no scan. A `VALIDATE CONSTRAINT` in the same transaction
  would scan the table under that lock, blocking writes, so the migration leaves it out;
  an operator may run it off-peak, and it changes nothing but the catalog flag.
- **Rows are not touched:** old pivot notices keep `business`.

**SQLite** has no `CHECK` on `kind` (`_sqlite_schema.py`), and the memory store none: no
migration. The Fluss table and its Iceberg tier store `kind` as a string: no migration.

### Upgrading

A reader older than #720 parses `kind` with `EventKind(row["kind"])` (`_codec.py`, the
CDC reader), and fails on `pivot`. So the writers switch one minor release after the
readers:

1. **#720's release** adds `EventKind.PIVOT`, the migration and the read rule, and keeps
   writing `business` (shipped).
2. **The next minor release** writes `pivot`: `PIVOT_NOTICE_KIND = EventKind.PIVOT`.

Upgrade every service that reads the log (trackers, analytics, CDC readers,
visualization) to the first before any participant runs the second. The changelog of the
second says so.

**What the upgrade to #720's release does, and what an operator sees after it** (tested
by #723):

- **PostgreSQL.** The first process that opens the saga log runs the migration of
  [The PostgreSQL migration](#the-postgresql-migration): once, under the advisory lock,
  without a table scan. Nothing is to be done by hand; `VALIDATE CONSTRAINT` is optional
  and can run off-peak. **SQLite** and the **memory** store need no migration: a SQLite
  log file written by 2.6.0 opens as it is and takes the new rows. **Fluss and Iceberg**
  store `kind` as a string: no migration.
- **Old rows read as they were written** ([Rows written before](#rows-written-before)):
  a saga that failed after a pivot before the upgrade stays `rolled_back` or `failed`
  in every report, the event-sourcing view and the listings; a choreographed pivot notice
  keeps the kind `business` and reads as a pivot notice. Only sagas that run after the
  upgrade are `partially_committed` or `forward_recovery` on the log. The classic saga
  storage and the tracker's records had the right status all along.
- **The `migrate` exception.** A saga that `sagaz migrate` copies from the classic
  layout, and that was also event-sourced, gets its row from the classic record and its
  events from the old stream. When it failed after a pivot, the embedded reports count
  it `partially_committed` (or `forward_recovery`), and the lakehouse reports, which read
  the events, `rolled_back` (or `failed`). It is the only case where the two disagree;
  the classic record is the right one.

### Participants keep recording the notice

The notice stays a participant activity, under the name `choreography.pivoted` with
status `completed`: a compensation reads it back (`_actions`, then `split()`) to know what
stays done, so it is state, not a report. Readers that show or count a participant's work
leave out an activity named `choreography.pivoted`, as they leave out the
`__transaction__` marker: the visualization's transaction detail (`steps`), and any
report on `saga_activity` (the analytics step records, `fact_execution`, since #722).

## Rows written before

Nothing already written is rewritten, reclassified or backfilled.

| Row | Written | Read as |
|---|---|---|
| A partially committed orchestrated saga, event-sourced or on the unified log | `CompensationStarted` … `SagaRolledBack`; the log row `rolled_back` | `rolled_back` |
| An orchestrated saga stopped for forward recovery, event-sourced or on the unified log | `CompensationStarted`, `SagaFailed`; the log row `failed` | `failed` |
| The same sagas in the classic saga storage (2.6.0 and later) | status `partially_committed` or `forward_recovery` | as stored |
| A choreographed pivot notice on the log | kind `business` | a pivot notice, by the read rule |
| A choreographed partially committed transaction | `TransactionStatusChanged` to `partially_committed` | `partially_committed` (it was always recorded; reports start counting it) |

- **No best-effort reclassification.** A stream cannot tell a pivot that stayed done
  from a step that has no compensation, nor a stopped forward recovery from a failed
  compensation reliably. A guess would make reports disagree with the log. The classic
  saga record, listeners and the `SagazSagaNeedsAttention` alert had the right status
  all along; they are where to look for the history.
- **`migrate` copies events as they are.** A saga copied from the classic layout gets its
  transaction row from the classic record (`partially_committed`), and, when it was also
  event-sourced, its log from the old stream, ending `SagaRolledBack`. The embedded
  report reads the row and the lakehouse reads the events, so for such a saga they
  disagree. It is the one parity exception. The same holds for a saga stopped for
  forward recovery: its row says `forward_recovery`, its old stream ends `SagaFailed`.
  #723 documents both with a fixture (`migrate_exception` in
  `tests/unit/core/_pre_720_rows.py`).
- **The changelog** of #720 says, under Fixed: a saga that fails after a pivot is now
  recorded as `SagaPartiallyCommitted` or `SagaStoppedForRecovery`, and its unified-log
  row has the matching status; events and rows written before keep `SagaRolledBack` /
  `rolled_back` and `SagaFailed` / `failed`, and reports count them as before. The
  changelog of #722 says which report columns are added and that `compensation_rate_pct`
  no longer counts `forward_recovery` (see below).

## Reports

Every summary counts the same statuses under the same names, so the lakehouse summaries
equal the embedded one on the same log.

### Status columns

`SagaQueries.FLOW_SUMMARY`, `SagaQueries.CHOREOGRAPHY_SUMMARY`, the Flink SQL
`FLOW_SUMMARY` and the Iceberg `FLOW_SUMMARY` have these columns, in this order:

| Column | Counts |
|---|---|
| `transactions` | every transaction |
| `completed` | `completed` |
| `rolled_back` | `rolled_back` only: clean rollbacks |
| `compensated` | the old name of `rolled_back`, unchanged until 3.0 |
| `partially_committed` | `partially_committed` (**new**) |
| `forward_recovery` | `forward_recovery` (**new**; always 0 for a choreography until #665) |
| `failed` | `failed` |
| `in_flight` | `executing` and `compensating` |
| `compensation_rate_pct` | see below |
| `p50_duration_ms`, `p95_duration_ms` | over the durations below |

`CHOREOGRAPHY_SUMMARY` keeps its trailing `avg_participants`. The new columns go after
`compensated`, so a reader that selects by name is unaffected.

- **`compensation_rate_pct`** is the share of ended transactions that did not complete:
  `100 × (rolled_back + partially_committed + failed) / (completed + rolled_back +
  partially_committed + failed)`. `forward_recovery` is in neither part: it has not
  ended, and nothing was compensated. For orchestrated sagas the rate counted a stopped
  saga as failed before (it was recorded as `SagaFailed`); a partially committed one was
  in it already, as rolled back.
- **Durations.** Orchestrated: from the start to the event that ended the run, for
  `completed`, `rolled_back` and `partially_committed`; none for `failed` and
  `forward_recovery`, as for `failed` today. Choreographed: from the first to the last
  non-lifecycle event, for every ended status, `partially_committed` included. Pivot
  notices count in that span, so a choreographed duration does not change with the new
  kind.

### Where each engine reads the status

- **Embedded (DuckDB).** Orchestrated: `dim_saga.status`, from the classic record or the
  log's `saga_transaction` row. `fact_saga_lifecycle` gains `partially_committed_at`, set
  from `updated_at` for that status, and the durations of `FLOW_SUMMARY` and
  `SAGA_LIFECYCLE_MILESTONES` use `COALESCE(completed_at, rolled_back_at,
  partially_committed_at)`. Choreographed: `fact_choreography_transaction.status`;
  `partially_committed` joins `FINISHED` in `analytics/_choreography.py` (so it gets an
  `ended_at` and a duration) and `_CHOREOGRAPHY_STATUSES` in `analytics/sources.py` (so
  the row's status wins over the projection, as for the others).
- **Flink SQL and Iceberg.** The status `CASE` maps `SagaPartiallyCommitted` to
  `partially_committed` and `SagaStoppedForRecovery` to `forward_recovery`;
  `SagaResumed` to `executing` and `SagaResolved` to its payload's `resolution`, each
  counted only when the status before it is `forward_recovery` (#873).
  `TransactionStatusChanged` already passes `partially_committed` through. The two
  queries stay the same SQL in two dialects.
- **`sagaz_flow_transactions{status}`** (the Iceberg collector) gains the
  `partially_committed` and `forward_recovery` series. The second is a gauge of
  orchestrated sagas waiting for a person, at the export's freshness: on the unified
  log, the counterpart of #674's `sagaz_saga_needs_attention`, which reads a saga
  storage.

### Other reports

- **`SAGA_SUMMARY`** gains `partially_committed` and `forward_recovery` columns;
  `compensated` keeps counting `rolled_back` and `compensating`.
- **`CHOREOGRAPHY_PARTICIPANTS` and `CHOREOGRAPHY_HOP_LATENCY`** count kind `business`
  only, so pivot notices leave them (by the analytics `_kind`, for old and new rows).
- **`fact_choreography_event.kind`** is `pivot` for a notice. `event_count` keeps counting
  every event of a transaction, control events included, as it does for compensation.
- **`CHOREOGRAPHY_FAILURES`** is unchanged: `left_inconsistent` counts `failed`.
- **`THROUGHPUT`** (Flink SQL) is unchanged: `events` counts every log entry.

## Projections and listings

#721 made `SagaSummaryProjection` apply the two outcome events, and #715 the two that leave
`forward_recovery`:

- `SagaPartiallyCommitted` sets `status = "partially_committed"`, `finished_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps` and `kept_steps`.
- `SagaStoppedForRecovery` sets `status = "forward_recovery"`, a new `stopped_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps`, `recovery_reason` and
  `recovery_attempts`; `finished_at` stays `None`, as the log's `ended_at` does.
- `error` is `"<error_type>: <error_message>"`, or only the message when `error_type` is
  empty (a resumed compensation); when both are empty it keeps the error seen before.
- `SagaResumed` (#715), only from `forward_recovery`, sets `status = "executing"`,
  increments `resumes`, sets `resumed_by`, merges `context_update` into `context`, clears
  `stopped_at`, `failed_step`, `error` and the recovery fields, puts the stopped step back
  to `pending`, and marks each skipped step `skipped` (listed in `skipped_steps`).
- `SagaResolved` (#715), only from `forward_recovery` and for a resolution of
  `RESOLUTIONS`, sets `status` to it, `finished_at`, `duration_ms` (from the start),
  `resolved_by`, `resolution_note` and `replayed_as`; `partially_committed` sets
  `kept_steps` to the completed steps. Either event from another status, or a resolution
  this version does not know, leaves the projection as it was.
- `ended` is true for the ended statuses of [the table](#the-statuses);
  `awaiting_recovery` is true for `forward_recovery`. `SagaStarted` (a new run under the
  same id) clears the new fields.
- `sagaz event-log` shows a resume's skipped steps and who resumed, and a resolution's
  status and who resolved.
- Old snapshots without the new fields load with their defaults, as for any field added
  to the projection. Old streams have neither event and read as before (`rolled_back`,
  `failed`).
- `sagaz event-log` prints the projection's status, and for `forward_recovery` the step
  it stopped at; its event lines show `pivot_steps`, `reason` and `attempts`.
- The asset monitor (`sagaz monitor --ui gradio`) offers both statuses in its filter. Its
  transaction detail leaves the `choreography.pivoted` activity out of `steps`, as the
  `__transaction__` marker, and shows a pivot notice's kind as `pivot` (by the read
  rule, so old rows too).

The listings of #674 (shipped) read, per saga: id, name, tenant, `failed_step` and when
it stopped.

- **Orchestrated**, `sagaz saga list --status <status>`: with `--storage-url`, the
  classic `list_sagas(status=)`, leaving out the tracker's `choreography` records and
  sagaz's reserved ones, with the `failed_step` from the saga's record (its first step
  that failed) and `updated_at` as when it stopped; with `--saga-log-url`, the
  orchestrated `saga_transaction` rows with that status, `updated_at` as when it stopped
  and the `failed_step` from the last `SagaPartiallyCommitted` /
  `SagaStoppedForRecovery`. A saga on the unified layout is on the log, and in the saga
  storage only if it also has `SagaConfig.storage`: list the log for it.
- **Choreographed**, `sagaz choreography list --status <status>`: the tracker's records
  (`--storage-url`) or the log's choreographed rows (`--saga-log-url`) with that status;
  the failed participant is in the tracker's `failure`, and when it stopped is the
  transaction's `ended_at`.
- Both read one tenant (`--tenant`, default `default`), or every tenant with
  `--all-tenants`; each row names its tenant. They print a page (`--limit`, 50 by
  default, and `--offset`), as a table or, with `--json`, as a JSON list.

The waiting gauge of #674 is `sagaz_saga_needs_attention{saga_name, status}`: how many
sagas of a name are `partially_committed` or `forward_recovery` in the saga storage,
set by `SagaStallMonitor` from one indexed count per poll
([Sagas that wait for a person](metrics.md#sagas-that-wait-for-a-person)).

## Who implements what

| Part | Issue |
|---|---|
| The two events, their payloads, `_EVENT_TYPES`, `TERMINAL_EVENTS`, `Publication` selectors, the schema registry example | #720 (shipped) |
| `_record_outcome`, no `CompensationStarted` before a stop, `resume_compensation` | #720 (shipped) |
| The unified log: `_STATUS`, ended statuses, `forward_recovery` with context and no `ended_at` | #720 (shipped) |
| `EventKind.PIVOT`, the PostgreSQL migration, the read rule (`LogEvent.is_pivot_notice`, `classified_kind`) on what the codecs and the CDC reader return | #720 (shipped) |
| Writing `pivot` (`PIVOT_NOTICE_KIND`) | one minor release after #720 |
| `migrate`: `FINISHED` and `_status_from` with the new statuses and events, `choreography_kind` for the notice | #720 (shipped) |
| `SagaSummaryProjection`, status reporting, the visualization leaving out the notice activity | #721 (shipped) |
| `FLOW_SUMMARY`, `CHOREOGRAPHY_SUMMARY`, `SAGA_SUMMARY`, `fact_saga_lifecycle.partially_committed_at`, the analytics `FINISHED`, `_CHOREOGRAPHY_STATUSES` and `_kind`, the notice activity left out of the steps | #722 (shipped) |
| The Flink SQL and Iceberg summaries, `sagaz_flow_transactions{status}` | #722 (shipped) |
| Transition tests for both styles, the migration on an old schema, old-row fixtures (including the `migrate` exception), embedded and lakehouse parity, the execution-guarantee matrix | #723 (shipped) |
| `sagaz saga list` and `sagaz choreography list --status`, and the waiting gauge | #674 (shipped) |
| `SagaResumed`, `SagaResolved`: payloads, registration, the adapter's transitions and their guard, the projection, `migrate`, `Publication`, `sagaz event-log`; the [forward recovery model](#forward-recovery-resume-and-resolve) | #715 |
| `resume_forward` in the engine, and its pickup after a restart | #716 |
| `resume_forward`, `pending_steps`, resolving, the claim on the classic storage, the CLI | #717, #835 |
| Tests across restarts and layouts | #718 |
| The lease and takeover of a classic claim whose holder died | #915 |
| `SagaResumed` and `SagaResolved` in the Flink SQL and Iceberg summaries, and in the lakehouse release gates | #873 |
| Forward recovery for a choreography, with the same decisions ([ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md)) | #665 |
