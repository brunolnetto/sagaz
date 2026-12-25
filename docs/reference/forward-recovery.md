# Forward recovery

A saga in `forward_recovery` waits for a person. This page is the reference for what that
person can decide, what each decision records and runs, and the guarantees around it.
[Pivots and forward recovery](../library/orchestration/pivots-and-forward-recovery.md#resuming-or-resolving-a-stopped-saga)
shows how to do it. The statuses, events and transitions are in
[Saga lifecycle](saga-lifecycle.md).

The first sections cover orchestrated sagas.
[Choreographed forward recovery](#choreographed-forward-recovery) gives a choreography the
same decisions.

## Resume and replay

A resume continues the original run. A [replay](../library/state/saga-replay.md) is a new
run under a new saga id, and the original stays as it was.

| | Resume (`resume_forward`) | Replay (`SagaReplay`) |
|---|---|---|
| Saga id and stream | The same: `SagaResumed` is appended | New ones |
| Starts from | The stored state: the steps that completed stay done, their results in the context | A snapshot (`from_checkpoint`) |
| Needs | The saga's stored state and step configuration | Snapshots |
| The stopped saga | Leaves `forward_recovery` | Stays there, until resolved (`replayed_as` links the two) |
| `SagaStarted` | Not recorded: the run, its start time and its `runs` count are the same | Recorded for the new run |

## Resuming

`SagaResumed` moves the saga to `executing`. Then:

- **What runs:** the pending steps, in the order of the step configuration. They are the
  step it stopped at and every step that had not completed. A step that completed does
  not run again. `pending_steps(saga_id)` lists them without running them.
- **The context** is the one stored at the stop, with the results of the completed steps.
  `context_update` is merged over it: a shallow merge, where a key replaces a key. The
  event records the update, so the history tells what the person changed.
- **Forward recovery applies again.** If the failed step fails again, its
  `@forward_recovery` handler is asked, with a full `max_retries` budget: the person's
  decision starts a new attempt. The run may stop again with another
  `SagaStoppedForRecovery`, whose `attempts` counts the runs since the resume. It may be
  resumed again, with no limit.
- **The end** is one of the usual outcome events:
  - `SagaCompleted`;
  - `SagaPartiallyCommitted`: no handler, or a step after another pivot;
  - `SagaRolledBack`: `COMPENSATE_PIVOT`;
  - `SagaFailed`.

  Their `duration_ms` counts from the run's start, the wait for a person included.
- **The status leaves `forward_recovery` first.** `SagaResumed` is recorded before a step
  runs. A process that stops after it leaves an `executing` saga whose last lifecycle
  event is `SagaResumed`. `continue_resumed(saga_id)` picks it up after a restart
  ([Rebuilding the run](#rebuilding-the-run)).

### What a person decides

Each decision has a handler answer with the same meaning:

| The person | `resume_forward` | The handler's `RecoveryAction` |
|---|---|---|
| Retries | `resume_forward(saga_id)`: the failed step runs again | `RETRY` |
| Retries with an alternative | `resume_forward(saga_id, context={"carrier": "backup"})`: the step reads the alternative from the context | `RETRY_WITH_ALTERNATE`, after setting `ctx["carrier"]` |
| Skips | `resume_forward(saga_id, skip=["ship"], context={...})`: `ship` does not run, the steps after it do | `SKIP` |
| Waits | Does nothing: the saga stays in `forward_recovery` | `MANUAL_INTERVENTION` |
| Settles it | `SagaResolved` ([Resolving](#resolving)) | none |
| Undoes the pivot | Not offered: see below | `COMPENSATE_PIVOT` |

- **The alternative is data, not code.** There is no separate "alternate" argument. A
  step chooses its alternative from the context, as it does after a handler's
  `RETRY_WITH_ALTERNATE`. So a person and a handler retry the same way.
- **A skipped step** does not run and has no result. It is not compensated if the saga
  is compensated later, as after a handler's `SKIP`. The steps that depend on it run, and
  `context_update` gives them what it would have. Its idempotency key is not claimed.
- **How a skip shows.** The projection shows a skipped step as `skipped`, and the event's
  `skipped_steps` records it, with no step event. A handler's `SKIP` leaves the step
  `failed` instead: it ran, and failed.
- **What may be skipped:** pending steps downstream of a completed pivot, the stopped
  step among them. A completed step cannot be skipped: it is done. Neither can a step
  that no completed pivot precedes: it can still be rolled back, so skipping it is not
  forward recovery. The API refuses such a `skip` before it records anything.
- **Undoing the pivot** is not a resume. sagaz does not compensate a saga that a person
  moved forward, as it does not undo one whose handler stopped. A person who undid the
  pivot outside sagaz resolves the saga with a note.

## Rebuilding the run

The engine rebuilds a resumed run from what the stopped run stored on the saga log, and
from the saga's step configuration. The code of the steps is the saga class's; their
state is the run's.

| | Where it is on the saga log |
|---|---|
| Status | The `saga_transaction` row |
| Context | The row's context: the initial context and the step results |
| Completed steps | Activities `completed` |
| The stopped step | `SagaStoppedForRecovery.failed_step` |
| Skipped by a person | `skipped_steps` of every `SagaResumed` since the run started |
| Skipped by a handler | Activities `failed` with a `StepSkippedError` |
| A resume under way | `executing`, and the last saga-level event is `SagaResumed` |

- **The pending steps** are the steps that did not complete, in the order of the step
  configuration. Steps skipped by a person or by their handler are not pending. A step
  its handler skipped failed and was passed over: the handler decided, and a resume does
  not run it again.
- **The completed steps** are taken as done, as a replay adopts them. Their results are
  in the context, and a completed pivot taints its ancestors again. A resumed run that
  compensates undoes them as the first run would have: with no handler, or after
  `COMPENSATE_PIVOT`. On the step chart they are adopted into a new chart.
- **Durations** count from the row's `started_at`.
- **A restart:** `Saga.continue_resumed(saga_id)` continues a saga left `executing` after
  `SagaResumed`, from the same state and without a second `SagaResumed`.
  - Nothing calls it by itself. The restarted process, or a person, calls it for each
    saga that `sagaz saga list --status executing` shows with a resume under way.
  - Its context is the stored one plus the results of the steps that completed since the
    resume: the `StepExecuted` events after it. The log writes the whole context when the
    run ends.
  - A step that was running when the process stopped runs again. With an idempotency key
    it fails with `StepInDoubtError` instead ([Idempotency](#idempotency)).
  - The decision's `context_update` and `skip` hold after the restart: they are in the
    stored context and in the event.
- **Not exclusive:** two `continue_resumed` calls for the same saga at once both run its
  pending steps. Call it from one place, as one restarted process does.
- **A key in doubt** is a failure inside forward recovery. The step's handler is asked,
  as for any failure, so the saga normally stops again.

## Resolving

`SagaResolved` ends the saga in the status its `resolution` names, without running a step:

- **`completed`:** the remaining work was done, outside sagaz or by a replay that
  completed (`replayed_as`, its saga id). The pivot's effects and the work after them are
  in place.
- **`partially_committed`:** the remaining work is left undone. Nothing was compensated,
  so every step that completed stays done: the projection's `kept_steps`.

`ended_at` is the resolution's time. Reports that count a duration for the status count
it from the start, the wait included. A replay is not checked: `replayed_as` is recorded
as given.

The saga log records `SagaResolved` and the row's status in one version-checked
`LogWrite`. The row gets `ended_at` and keeps its context. A resolution runs no step and
notifies no listener, since nothing ran.

## The operator API

`sagaz.Saga` has the entry points. They wrap the engine of
[Rebuilding the run](#rebuilding-the-run).

```python
saga = OrderSaga(config=config)  # the saga's class and configuration: its saga log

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
  returns the final context, as `run` does. It raises `SagaFailedError` if the resumed
  run fails or stops again. A single step name is accepted as `skip="ship"`.
- **`pending_steps(saga_id, *, tenant=None)`** returns the step names, in execution order.
- **`continue_resumed(saga_id, *, tenant=None)`** goes on with a resumed run whose process
  stopped before it ended. It returns the final context, as `resume_forward` does. It
  refuses a saga that is not `executing` after `SagaResumed`, with
  `NotAwaitingRecoveryError`.
- **`resolve(saga_id, *, resolution, resolved_by, note="", replayed_as=None, tenant=None)`**
  returns the `SagaResolved` it recorded.
- **`compensate_stopped(saga_id, *, ordered_by, note="", tenant=None)`** undoes a saga
  stopped before any pivot ([Compensating a stopped saga](#compensating-a-stopped-saga)).
  It returns the final status, `ROLLED_BACK` or `FAILED`. It refuses a saga with a
  completed pivot, and an empty `ordered_by`, with `ValueError`.
- **The tenant:** each entry point runs in the ambient tenant scope, or as `tenant=`: a
  `TenantContext` or a tenant id, resolved through `SagaConfig.tenant_registry`. A resume
  runs steps, so the tenant's quotas apply to it, as to `run`.

Refusals record and run nothing:

- `NotAwaitingRecoveryError` when the saga is not in `forward_recovery`, or another
  operator decided first.
- `ConcurrencyError`, its parent, for a loser that read the status before the winner
  wrote it.
- `ValueError` for an unknown saga, a `skip` that is not allowed, a `context` that changes
  `saga_id` or `tenant_id`, or a `resolution` outside `RESOLUTIONS`.

### The command line

The CLI sits next to `sagaz saga list --status forward_recovery`:

```bash
sagaz saga pending order-42 --saga shop.sagas:OrderSaga
sagaz saga resume order-42 --saga shop.sagas:OrderSaga \
    --context '{"carrier": "backup"}' --skip gift_wrap --by alice --note "truck broke down"
sagaz saga resolve order-43 --resolution completed --by bob --note "shipped by hand" \
    --saga-log-url postgresql://app@db/orders     # or --saga
sagaz saga compensate order-44 --saga shop.sagas:OrderSaga --by carol --note "customer left"
```

- **`pending`, `resume` and `compensate`** run the saga's code, so they take
  `--saga module:attr`. It names the saga's class (built with no arguments), an
  instance, or a factory that returns one. Its configuration gives the saga log.
- **`resolve`** runs no code. `--saga-log-url`, or `SAGAZ_SAGA_LOG_URL`, is enough;
  `--saga` uses the saga's configured log instead.
- **Every command** takes `--tenant`. A refusal exits with status 1 and says why.
- **`sagaz saga list`** shows `UNDOABLE` `yes` for a saga stopped before any pivot.
  `sagaz saga show` says which decisions a stopped saga allows.

## Compensating a stopped saga

Before a pivot, a failed step rolls the saga back.
`@forward_recovery(step, before_pivot=True)` asks the handler in that case too. The
handler can then stop the saga instead, for an input a person can fix, such as a wrong
postal code. The stop is the same: `SagaStoppedForRecovery`, status `forward_recovery`,
with `reversible` true. The saga can still be undone, so a person has three choices:

| Choice | API | What runs |
|---|---|---|
| Resume, with corrected values | `resume_forward(saga_id, context=...)` | The stopped step and the steps after it |
| Resolve | `resolve(saga_id, resolution=...)` | Nothing |
| Compensate now | `compensate_stopped(saga_id, ordered_by=...)` | The compensations of the completed steps, as when a run fails |

- **What the handler may answer before a pivot:** `RETRY`, `RETRY_WITH_ALTERNATE` and
  `MANUAL_INTERVENTION`. `SKIP` and `COMPENSATE_PIVOT` only make sense once a pivot
  completed, so the saga stops, with `reason` `invalid_answer`. `resume_forward(skip=)`
  refuses such a step too ("no completed pivot precedes it").
- **The decision:** `CompensationStarted`, with `ordered_by` and `note`, is recorded first
  and is the decision. The saga log accepts it only from `forward_recovery`, so one of a
  resume, a resolution and a compensation wins ([One operator wins](#one-operator-wins)).
- **Compensating:** the saga is stored `compensating`, then compensated as a failed run
  is. The run ends `rolled_back`, or `failed` if a compensation failed. A process that
  stops meanwhile leaves a `compensating` saga: `resume_compensation` or a
  `RecoveryWorker` finishes it.
- **The wait:** while a saga waits, the effects of its completed steps stay in place,
  such as reserved stock or held funds.
  `@forward_recovery(..., before_pivot=True, max_wait=3600)` bounds the wait. A
  `RecoveryWorker` compensates a saga whose stop is older, with `ordered_by` set to the
  worker's id. Without a worker, or without `max_wait`, the saga waits until a person
  decides.
- **`max_wait` needs `before_pivot=True`:** a stop after a pivot cannot be undone.
- **After a pivot**, nothing changes: `compensate_stopped` refuses the saga. The
  handler's `COMPENSATE_PIVOT` remains the way to undo a pivot.
- **Choreography:** a choreographed transaction already has `choreography.compensate`,
  so the opt-in is for orchestration only.

## A partially committed saga is not resumed

`resume_forward` refuses a `partially_committed` saga, and no transition leaves that
status. A replay does its remaining work, under a new saga id. The reasons:

- **It is ended.** Every reader relies on an ended status not changing: `ended_at`, the
  `TERMINAL_EVENTS`, the report durations, the waiting gauge and the listings. Reopening
  one would make "ended" mean "ended for now" in all of them.
- **Its steps after the pivot were compensated.** Running them again is not the
  continuation of the run but a new attempt at its outcome. The compensations undid their
  effects and released their idempotency keys, so they would run again with new effects.
  That is what a replay is, with a new id and its own history.
- **A choreography cannot do it either.** A participant forgets what a compensation
  undid, so nothing could tell which actions to run again.

The saga stays in `sagaz saga list --status partially_committed` until a person deletes
it.

## One operator wins

Two people may resume, resolve or compensate the same stopped saga at once. Exactly one
succeeds. The other gets an error, and nothing of theirs is recorded or run.

The saga log enforces it. The adapter accepts a decision only for a transaction in
`forward_recovery`, and its status change is version-checked in the same atomic
`LogWrite` as the event. The loser either:

- reads the status after the winner's write, and gets `NotAwaitingRecoveryError`; or
- read it before, and loses the version check, with `ConcurrencyError`, its parent.

Either way, the loser wrote nothing. A decision is not queued or merged with the other:
the loser reads the new status and decides again.

## Idempotency

A resume runs a step again, so it relies on what protects a step that ran before:

- **A completed step** is not run again: the stored state says it completed.
- **The stopped step raised**, so its effect is taken as not done, as compensation does.
  Its idempotency key was released when it raised, so it runs again.
- **A step whose idempotency key completed** does not run: its effect happened and its
  result was lost. Its stored result goes into the context.
- **Where keys live:** in `SagaConfig.storage`. A saga without one keeps them in its
  process's memory, so after a restart a step that was running runs again, instead of
  failing in doubt.
- **A key claimed and not completed** means a run stopped inside the step. The step fails
  with `StepInDoubtError`, without running. Forward recovery handles that failure like any
  other, so the saga normally stops again. A person checks, calls `release_step_key()`,
  and resumes.
- **The decision itself** is recorded once. A second resume of the same stop is refused
  ([One operator wins](#one-operator-wins)), so a retried request does not run the steps
  twice.

## Choreographed forward recovery

[ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md) designs forward
recovery for a choreography; its transitions are in
[Transitions: choreographed transactions](saga-lifecycle.md#transitions-choreographed-transactions).
A participant sees only its own handler, so its recovery handler decides for that
handler. The decisions keep their meanings:

| Decision | Orchestrated | Choreographed |
|---|---|---|
| `RETRY` | The step runs again | The participant runs its handler again on the same event |
| `RETRY_WITH_ALTERNATE` | The step runs again and reads the alternative from the context | The recovery handler returns `(RecoveryAction.RETRY_WITH_ALTERNATE, data)`, since there is no shared context. The handler runs again on the event, with that `data` merged over its `data`; the event in the log is not changed |
| `SKIP` | The step has no result and no compensation; the steps after it run with what the context gives | The event is handled as done, with no compensation. The chain goes on with what the recovery handler emits, which may be nothing |
| `MANUAL_INTERVENTION` | `SagaStoppedForRecovery`, `forward_recovery` | No `choreography.compensate`; the stop notice `choreography.stopped` moves the tracker to `forward_recovery` |
| `COMPENSATE_PIVOT` | Everything is undone, `rolled_back` | Not supported: participants forget what a pivot committed. It is an unusable answer, and the participant stops |
| A person resumes | `SagaResumed` | A `choreography.resume` request for one stop. The stopped participant claims the stop, publishes `choreography.resumed` and runs its handler again on the event it failed |
| A person resolves | `SagaResolved` | A `choreography.resolve` request for the transaction. Each stopped participant claims its open stops and publishes `choreography.resolved` for each, with the fields of `SagaResolved` |

The rules:

- **The recovery handlers:** `@forward_recovery` and `on(..., recover=)`, asked after a
  recorded pivot only. The failing participant carries out `RETRY`, the alternate and
  `SKIP` in the same delivery. `MANUAL_INTERVENTION`, or an unusable answer, records a
  stop and compensates nothing.
- **When a stop is published.** `choreography.stopped` is published only for a failure
  downstream of a completed pivot. That is, the participant has recorded a
  `choreography.pivoted` notice whose last lineage hop is in the failed event's lineage.
  Before a pivot, a failure compensates.
- **Recording the stop.** On the saga log, the stop and its notice are one write. On the
  memory state, the stop is recorded first, and a redelivery of the failed event
  publishes the notice again.
- **The stopped participant publishes the facts**, not the operator. A person publishes a
  request, `choreography.resume` or `choreography.resolve`. The participant claims the
  stop in its state, and only the winner publishes the fact. A request that loses gets
  `choreography.recovery_refused` and moves nothing.
- **Making a request:** `ChoreographyEngine.resume()` and `resolve()`, or
  `sagaz choreography resume` and `resolve`.
- **One operator wins** by the claim in the stopped participant's state, not by the
  tracker's record.
- **A resume answers one stop, a resolution the transaction.** With two open stops, a
  resume of one leaves the transaction in `forward_recovery`. A `choreography.resolve`
  names no stop: every stopped participant answers each of its open stops, one
  `choreography.resolved` per stop.
- **Racing resolutions.** Two resolutions that win different stops with different
  resolutions end the transaction `partially_committed`. The log may record `completed`
  first, from the one seen first.
- **The stop takes precedence over a completion.** A completion event from another branch
  while a stop is open is recorded, and the transaction stays in `forward_recovery`.
  Once the stop is resumed, the recorded completion makes it `completed`.
- **A stop suspends the deadline.** The owner of the transaction's deadline suspends it
  on the stop notice. It resumes it, with the budget that remained, when the last open
  stop is resumed; a resolution ends it. A resume does not judge lateness again: the
  rerun is not a new delivery.
- **The status stays a function of the facts.** In order of precedence:
  1. a `choreography.compensate`: the compensation statuses;
  2. a resolution;
  3. a stop without an answer: `forward_recovery`;
  4. a completion event: `completed`;
  5. else `executing`.

  So a compensation that arrives while a participant is stopped wins. It may come from a
  deadline that expired before its owner received the stop. The transaction then ends
  `partially_committed` (or `failed`), and the stop can no longer be resumed.
- **`forward_recovery` is not ended:** `ENDED` does not include it and `ended_at` stays
  `NULL`. Its changes are `TransactionStatusChanged` entries like the others. A
  choreographed transaction in `forward_recovery` counts in
  `sagaz_saga_needs_attention`, under the saga name `choreography`.
- **The log kind** of the six recovery events is `recovery`
  ([Log kinds](lifecycle-reports.md#the-log-kinds-of-choreography-events)).

The payloads of the six events are in the ADR. They map to the orchestrated events:

- `choreography.stopped` carries the fields of `SagaStoppedForRecovery`: `failed_step`
  as `failed_event_type` and `failed_event_id`, `pivot_steps` as `pivots`.
- `choreography.resumed` carries those of `SagaResumed`: `context_update` as
  `data_update`, `skipped_steps` as `skipped`.
- `choreography.resolved` carries those of `SagaResolved`.
