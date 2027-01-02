# The saga kernel

[ADR-046](adr/adr-046-deterministic-saga-kernel.md) moves the saga engine's decisions into
a pure kernel, `sagaz.kernel`, under an asyncio shell and an embedding shell. This page
describes the vocabulary the kernel has so far. It is for contributors.

!!! warning "Internal and unstable"
    Nothing under `sagaz.kernel` is part of the public API. The names are not in
    `sagaz.__all__`, and they may change or disappear in any 3.x release. Since v3.2.0
    `Saga.run()` runs on them by default, through
    [the asyncio shell](#the-asyncio-shell).

## What is there

| Phase | Issue | Contents |
|---|---|---|
| 1 | [#1116](https://github.com/brunolnetto/sagaz/issues/1116) | The pure helpers both engines share: step and compensation levels, backoff, retry classification, the lateness judgement |
| 2a | [#1117](https://github.com/brunolnetto/sagaz/issues/1117) | The types, the canonical serialization, derived ids and the conformance harness |
| 2b | [#1118](https://github.com/brunolnetto/sagaz/issues/1118) | The orchestration transitions of ADR-046 section 3: `step()` and its conformance corpus |
| 2b | [#1118](https://github.com/brunolnetto/sagaz/issues/1118) | The asyncio shell behind an opt-in switch, and its side-by-side comparison with the 3.x engine |
| 2c | [#1121](https://github.com/brunolnetto/sagaz/issues/1121) | The step chart's transition table, and the configuration `step()` writes |
| 2d | [#1120](https://github.com/brunolnetto/sagaz/issues/1120) | Hooks, steps and compensations on a copy of the context: `CallHook` and `HookReturned` |
| 2e | [#1119](https://github.com/brunolnetto/sagaz/issues/1119) | The journal of each transition's input on the saga log, and the state rebuilt from it |
| 3a | [#1122](https://github.com/brunolnetto/sagaz/issues/1122) | The choreography participant's transitions of ADR-046 section 4: `participant_step()` and its conformance corpus |

The kernel imports only itself and pure standard-library modules, and
`scripts/check_side_effects.py` counts no clock, id, sleep or scheduling site in it.
Tests enforce both (`tests/unit/test_import_layering.py`, `tests/unit/kernel/`).

## The signature

```python
step(plan: SagaPlan, state: KernelState, event: KernelEvent, now: datetime
     ) -> tuple[KernelState, tuple[Command, ...]]
```

`Step` is this signature as a `Protocol`, and `sagaz.kernel.step` is the orchestration
kernel (#1118). A step function is synchronous and reads only its four arguments. `now`
is an aware datetime; `check_now(state, now)` converts it to UTC and refuses a naive
value or one earlier than `state.last_now`.

## The values

Every value is a frozen dataclass. JSON payloads (the context, a step's result) are
frozen too: objects become read-only mappings, arrays become tuples. A value refuses a
field of the wrong type when it is built.

| Kind | Names |
|---|---|
| Plan | `SagaPlan`, `PlanStep`, `RetryPlan`, `CompensationPlan`, `RecoveryPlan` |
| State | `KernelState`, `StepState`, `Failure`, `Stop`; `empty_state()` is the state before `Start` |
| Input events (`KernelEvent`) | `Start`, `StepSucceeded`, `StepFailed`, `StepCancelled`, `TimerFired`, `CompensationSucceeded`, `CompensationFailed`, `RecoveryDecided`, `OperatorResumed`, `OperatorResolved`, `Recovered`, `HookReturned`, `RunCancelled` |
| Commands (`Command`) | `WriteLog`, `RunStep`, `CancelStep`, `RunCompensation`, `CancelCompensation`, `AskRecovery`, `ScheduleTimer`, `CancelTimer`, `CallHook`, `Notify` |

These are the orchestration names of ADR-046 section 3. The choreography participant's
names of section 4 are in [The participant transitions](#the-participant-transitions).

#1118 added to the shapes of #1117 what the transitions read: a step's compensation and
forward recovery settings, the plan's `participant`, the timers' due times
(`KernelState.timers` maps each key to its instant, so `Recovered` can schedule it again),
and the fields the outcome rows need (`started_at`, `stop`, `finished`...). The state's
shape is version 2.

## Canonical bytes

`to_canonical(value)` gives the bytes ADR-046 section 6 defines: `canonical_value`, then
JSON with sorted keys, no spaces, UTF-8, and no NaN or infinity.

- Datetimes are aware and written in UTC. A naive datetime is refused, when a value is
  built and when it is decoded.
- Durations are integer microseconds.
- A `frozenset` becomes a sorted list. Commands keep their emission order
  (`commands_to_canonical`).
- An event or a command carries its class name as `"type"`. The state carries
  `"kernel": 1`, the version of its shape.

`from_canonical(data, kind)` decodes the bytes back, and
`from_canonical(to_canonical(value), type(value)) == value` for every value.
`from_canonical(data, KernelEvent)` or `from_canonical(data, Command)` accepts any event
or command. `canonical_value` moved from `sagaz.core.storage.canonical` into the kernel;
the old path re-exports it.

## The orchestration transitions

`step(plan, state, event, now)` folds one input. Its commands start with exactly one
`WriteLog`, then the effect commands in emission order, as ADR-046 section 2 requires: the
shell commits the write, then runs the effects. Once the transaction exists, every write
starts with the transition's journal row ([The journal](#the-journal-and-the-state-from-the-log));
an input before `Start` writes nothing and returns `WriteLog({})`, which the shell skips.
An input the state does not expect is journaled and changes nothing else but `last_now`:
a completion of an attempt that no longer runs (it is *stale*, section 10 answer 1), a
timer that was cancelled or already fired, an answer to a saga that is not stopped.

| Flow | Inputs | What the kernel does |
|---|---|---|
| Start | `Start` | Inserts the transaction, writes `SagaStarted`, schedules `deadline` if the plan has one, starts the first level |
| A level | `StepSucceeded` | Merges a JSON-object result into the context, taints a pivot's ancestors, writes `StepExecuted`; once no step of the level is at work, opens the next one, or completes |
| Retries | `StepFailed`, `TimerFired("retry:<step>:<n>")` | A failure that is not permanent, with retries left, waits `RetryPolicy.wait` on a `retry:` timer; the next attempt gets a new number |
| Timeouts | `TimerFired("timeout:<step>:<n>")` | `CancelStep`, then the attempt counts as failed with a `TimeoutError` |
| Failure strategies | `StepFailed`, `TimerFired("grace:<level>")` | `fail_fast` cancels the level's other steps at once, `wait_all` waits for them, `fail_fast_grace` schedules `grace:<level>` and cancels what still runs when it fires |
| Deadline | `TimerFired("deadline")` | Cancels every step at work; the saga fails with a `SagaTimeoutError` |
| Cancellation | `RunCancelled` | The task running the saga was cancelled (#969): cancels every step at work; the saga fails with a `SagaCancelledError` and compensates. Once it compensates, a cancellation changes nothing |
| A refused result | `StepFailed(returned=True)` | The step's action returned a result the run refuses (#729): the step fails at once, with no retry and no handler, and is compensated as a step that completed |
| A key in doubt | `StepFailed(unstarted=True)` | The step did not run (#569): a compensation that covers a start leaves it alone |
| Compensation | `CompensationSucceeded`, `CompensationFailed`, `compensation-timeout:` and `compensation-retry:` timers | `CompensationStarted`, then the compensation levels in reverse dependency order, declaration order inside; tainted steps and reached pivots stay done |
| Outcome | | `SagaCompleted`, `SagaRolledBack`, `SagaPartiallyCommitted` (a reached pivot stays done), `SagaFailed` (a compensation failed) or `SagaStoppedForRecovery` |
| Forward recovery | `AskRecovery` out, `RecoveryDecided` in | `retry`/`retry_alt` start a new cycle of attempts, `skip` records a `StepSkippedError` and goes on, `compensate` undoes the pivots too, `manual` and everything else stops the saga in `forward_recovery` |
| Operators | `OperatorResumed`, `OperatorResolved` | The first answer to a stop wins; a second one is refused |
| Nested saga | `StepSucceeded(pivoted=True)`, `StepFailed(node_status=...)` | The child is a step (section 10, answer 6): a child that reached its pivot makes the step a pivot; a stopped child stops the parent; a child that failed to compensate makes the parent fail |
| Hooks | `CallHook` out, `HookReturned` in | See [Hooks on a copy](#hooks-on-a-copy) |
| Restart | `Recovered` | Runs again the attempts, questions and compensations at work, and schedules every timer again, in `(due_at, key)` order |

The rows are those the 3.x engine writes for the same run, gathered into one write per
transition. So a transition that moves the status twice, such as a failure whose
compensation has nothing to undo, writes only the last status: the transaction's
`version` counts fewer changes than the 3.x engine's.

### Settled for #1118

**The `WriteLog` shape.** `WriteLog.log_write` is plain JSON with up to five keys, each
present only when the transition writes it:

- `transaction`: the transaction to insert: `flow`, `status`, `started_at`, `context`;
- `status`: the status change: `status`, `expected_version`, `ended_at` (set for an end),
  `context` (`null` keeps the stored one);
- `events`: the lifecycle events, in order: `event_id`, `event_type`, `occurred_at`,
  `payload` (with `saga_name` and `metadata.attempt`, as the 3.x recorder writes it); the
  first is the transition's `KernelStep` journal row (#1119);
- `activities`: the step activities: `name`, `status`, `attempt`, `result`, `error`,
  `ended_at`, `duration_ms`;
- `configuration`: the step chart's configuration, on the step chart only (see
  [The step chart](#the-step-chart)). It is not a row: the shell keeps it on the saga.

Instants are ISO 8601 strings in UTC, durations in milliseconds as the log stores them.
The asyncio shell builds a `LogWrite` from it: it adds the transaction id, the
participant as `source`, `initiator` and `participant`, the event kind `lifecycle`, the
event version and the tenant, and leaves `sequence`, `recorded_at` and `updated_at` to
the store.

**The participant string.** Orchestration passes `SagaPlan.participant` to
`derive_id`: the saga log participant, `"orchestrator"` unless `Meta.participant` names
the service. Event ids are `derive_id(transaction_id, participant, next_id)`.

**The hook outcome event.** The event that returns a hook's changes (section 10,
answer 7) is `HookReturned(hook, step, context_update)`; see
[Hooks on a copy](#hooks-on-a-copy).

## The step chart

ADR-046 section 10, answer 2: the kernel owns the transition table of the step chart
(ADR-040, [#1121](https://github.com/brunolnetto/sagaz/issues/1121)).
`sagaz/kernel/_step_chart.py` holds the chart as data: the step states, the step and saga
events with their sources and targets, the guards by name, the persisted state values
(`step_state_value`) and the functions that read a configuration (`lifecycle_state`,
`step_states`, `validate_configuration`). `sagaz.core.execution.step_statechart` builds
the python-statemachine chart from that table, for validation, diagrams and the 3.x
engine; its names and import path do not change. A test compares the chart built from
the table with the chart 3.x built before (`tests/unit/kernel/step_chart_reference.json`).

With `SagaPlan.step_chart` (the saga's `use_step_statechart`) the kernel does what the
3.x engine does on the chart:

- **Each step is stored `executing` before its action runs** (#967): the transition that
  starts a step writes its activity as `executing`, with `ended_at` null.
- **Each transition that changes the configuration writes it**, as `configuration` in
  the `WriteLog`. `chart_configuration(plan, state)` computes it from the state: each
  step's region is driven from `pending` by the chart events its status stands for
  (`executing`, `waiting` and `asking` are `start`; `failed`, `cancelled` and `skipped`
  add `fail`; `completed` adds `succeed`, and `taint` for a tainted step; the
  compensation statuses add `compensate`, then `compensated` or `compensation_failed`).
  An event the region has no transition for leaves it where it is. An ended saga is flat:
  `completed`, `rolled_back` (`partially_committed` too) or `failed` (`forward_recovery`
  too, as `fail_unrecoverable`).

No chart runs on the kernel path: the shell binds `saga._state_chart` to each written
configuration the way a stored chart is restored, so no guard or callback of the chart
calls into the saga, and `state_configuration`, `get_step_states()` and
`in_doubt_steps()` read what they read on the 3.x engine.

`tests/unit/kernel/test_step_chart.py` runs every input sequence of the corpus with
`step_chart` on, and checks that each configuration the kernel writes is one the
python-statemachine chart reaches from the previous one by its own transitions. An
operator's resume starts a fresh chart that adopts the completed steps, as 3.x's
`resume_forward` does; an operator's resolution moves a stopped saga from one ended
configuration to another, which no chart does.

### Hooks on a copy

Section 10, answer 7, as [#1120](https://github.com/brunolnetto/sagaz/issues/1120) does
it. A plan step lists its hooks (`PlanStep.hooks`), and the kernel emits
`CallHook(hook, step)` where the 3.x engine calls each one:

| Hook | Emitted |
|---|---|
| `on_enter` | After `Notify("on_step_enter")`, before the step's first `RunStep` |
| `on_success`, `on_exit` | Around `Notify("on_step_success")` |
| `on_failure`, `on_exit` | Around `Notify("on_step_failure")`, for a skipped step too |
| `on_exit` | When a step at work is cancelled (a failed sibling, a grace, the deadline) |
| `on_compensate` | After `Notify("on_compensation_start")`, before the first `RunCompensation` |

The shell calls the hook on a copy of the context and returns what it changed in place,
and the dict it returned, as `HookReturned(hook, step, context_update)`; the kernel merges
`context_update` into the context. The shell runs the effect commands in their emission
order and applies the `HookReturned` before the next command, so a step started after
`on_enter` sees its changes. A step's action and its compensation run on a copy too: the
shell reports what they changed in place as `HookReturned("action", step, ...)` or
`HookReturned("compensation", step, ...)` just before their outcome event.

A hook can return after the transition that ended or stopped the saga, as `on_success` of
the last step does. Its changes then write the same status again, with the context, since
the 3.x engine writes the context after its last hook. So the transaction's `version`
counts one more change.

`HookReturned` writes no row of its own: the changes reach the 3.x rows in the context an
end or a stop writes. It is an input, so its transition's journal row
([below](#the-journal-and-the-state-from-the-log)) records it with its `context_update`,
and the state rebuilt from the log has the changes.

## The journal and the state from the log

ADR-046 section 10 answers that the kernel's state is a fold of the log (answer 3) and
that timers are log events (answer 4). #1119 records what no 3.x row carries in one
lifecycle event per transition, `KernelStep`, the first of the transition's write. Its
`occurred_at` is the transition's `now`, and its payload holds:

- `input`: the event the transition consumed, as `encode` writes it. Every `TimerFired`
  the kernel consumed is there, and every input it ignored, such as a stale completion
  (answer 1: "recorded, not carried on"), and every `HookReturned` with its
  `context_update`. A `Start`'s `context` and a `StepSucceeded`'s
  `result` are left out when the same write's `SagaStarted` or `StepExecuted` carries the
  same value, so a step's result is not stored twice more;
- `next_id`: the id counter of section 5 after the transition;
- `timers`: the transition's `ScheduleTimer` and `CancelTimer` commands, in emission
  order, as `[key, due_at]` and `[key, null]`. The grace window of `fail_fast_grace` is
  its `grace:<level>` timer; the deadline, the timeouts, the retry backoffs and the
  compensations' timers are timers too.

`sagaz.kernel` reads the rows back (`read_log`), with a transaction's lifecycle rows in
log order as mappings of `event_type`, `occurred_at` and `payload`:

- `state_from_log(plan, rows)` folds the journaled inputs through `step()` from the
  empty state, and gives the state the run left, every field included;
- `replay_log(plan, rows)` gives the transitions themselves: their commands are the
  original ones, byte for byte (assertion 3 of section 6);
- `pending_timers(rows)` gives the pending timers from the `timers` changes alone,
  without a plan or a replay.

Each replayed transition must give the recorded id counter and timer commands; otherwise
the log misses rows, or the saga's plan changed since the run, and `LogMismatchError` is
raised. In the shell, `_kernel_log.load_state(log, transaction_id, plan)` reads the rows
from a saga log store. The shell does not resume a run from it yet; a restarted shell has
what it needs: the rebuilt state and `Recovered`, which runs again what was at work and
schedules the pending timers again.

**The storage format.** `KernelStep` is a lifecycle event like the others: no table,
column or event kind is added, so every store and every 3.x reader takes it as it is.
The kind stays `lifecycle`, because a reader older than 2.6.1 fails on a kind it does
not know. A reader that does not know the type skips it: `SagaEvent.from_dict` returns
an `UnrecognizedEvent`, which the summary projection does not fold, and the resume logic
of `_stored_run.py` does not count it as a saga event. A log without journal rows, written
by the 3.x engine or by the shell before #1119, loads as before; `state_from_log` returns
`None` for it. The cost is one row per transition.

The conformance suite (`tests/conformance/from_log.py`) rebuilds the state after every
input of every corpus scenario and compares it with the live one, field by field, replays
the commands, and goes on from the rebuilt state. The `restart_*` scenarios restart
(`Recovered`) while each kind of timer is pending. `tests/unit/kernel_shell/` does the
same for the shell's runs, with the real clock, on the in-memory and SQLite logs (and
PostgreSQL in `tests/integration/`).

## The participant transitions

ADR-046 section 4, [#1122](https://github.com/brunolnetto/sagaz/issues/1122). A
choreography participant runs one kernel instance per participant and transaction:

```python
participant_step(plan: ParticipantPlan, state: Participation, event: KernelEvent,
                 now: datetime) -> tuple[Participation, tuple[Command, ...]]
```

It decides what 3.x's `ChoreographyEngine` decides for that participant, with the same
published events and payloads. Nothing runs on it yet: the engine is unchanged, and its
asyncio shell is the next step of #1122.

| Kind | Names |
|---|---|
| Plan | `ParticipantPlan` (its name and former names, handlers, joins, completion events, `act_after_completion`, `shared_deadlines`, `late_completion_hold`, its default deadline policy, the engine's compensation settings), `HandlerPlan`, `UndoPlan`, `JoinPlan` |
| State | `Participation`: the actions recorded (the pivot, stop and resume notices among them, as 3.x keeps them), the deliveries at work (`Delivery`), the event ids handled, the tombstone (`ended`), a held late completion, the owned deadline (`OwnedDeadline`), the stops (`ParticipantStop`), the compensations at work (`Undoing`), the joins' contributions and the timers. `empty_participation()` is the state before the participant took part |
| Values | `Envelope` (an `Event` without what the shell adds: the trace context, the blueprint's stamp, the signature), `Hop` (a lineage hop), `CarriedDeadline` (a `SharedDeadline`) |
| Input events | `Begin`, `Delivered`, `Emitted`, `HandlerSucceeded`, `HandlerFailed`; and the orchestration kernel's `CompensationSucceeded`, `CompensationFailed` (`step` is the compensated action's event id), `RecoveryDecided` (`step` is the failed event's id), `TimerFired`, `Recovered` |
| Commands | `RunHandler`, `CancelHandler`, `Observe` (the `outcome` 3.x counts); and `WriteLog`, `RunCompensation`, `CancelCompensation`, `AskRecovery`, `ScheduleTimer`, `CancelTimer`, `Notify` (the listener calls, `step` being the delivery's event id) |

`Emitted` is an event a running handler publishes. 3.x publishes it at once, inside the
handler, and records the handler's action with it, so the kernel takes each one as an
input: the shell feeds it when the handler calls `emit()`, and publishes what the
transition writes before `emit()` returns.

| Flow | Inputs | What the kernel does |
|---|---|---|
| Begin | `Begin` | Publishes the first event (`begin`), with the owner's deadline: `deadline` on its due time; an event-time one is carried by the event |
| A delivery | `Delivered` | In 3.x's order: a duplicate id does nothing; a control event is acted on; a compensated part refuses (`after_compensation`); a late event is refused (`late`) and its owner asks for compensation once (`reason="late event"`); a completed part refuses (`after_completion`) unless `act_after_completion` or a completion event; otherwise `RunHandler` |
| Attempts | `HandlerSucceeded`, `HandlerFailed`, `timeout:<id>:<n>` and `retry:<id>:<n>` timers | `on_step_enter`, then at most `attempts` runs under their timeout; a failure that is not permanent waits `RetryPolicy.wait`, `retry_after` first. A completion or an emit of an attempt that no longer runs is stale |
| Emits | `Emitted` | A pivot announces itself first (`choreography.pivoted`), once; a handler with a compensation records its action, once; then the event goes out, caused by the one handled |
| The end of a handler | | Success: the pivot announced and the action recorded if not yet, `handled` (`recovered` after a recovery). Failure: a `when="started"` handler recorded, then `choreography.compensate` with the failed event (`failed`) |
| Completion | `Delivered` of a completion event | Ends the part (`completed`, the actions forgotten, the deadline cleared); a late one holds the actions on a `hold` timer, or until the owner's compensation |
| Compensation | `Delivered(choreography.compensate)`, `CompensationSucceeded`, `CompensationFailed`, `compensation-timeout:` and `compensation-retry:` timers | Answers the open stops, ends the part (`compensated`), keeps what a pivot notice's lineage names and its own pivots, undoes the rest newest first with each compensation's attempts, then publishes `choreography.compensated` |
| Late undo | an emit or a success after the compensation | Undoes the action at once (a pivot's is kept), then a second `choreography.compensated` marked `late` |
| Deadline | `TimerFired("deadline")` | The owner asks for compensation (`reason="deadline exceeded"`) unless the deadline was claimed (a late event) or is suspended |
| Stops and the deadline | `Delivered(choreography.stopped)`, `Delivered(choreography.resumed)` | The owner suspends its deadline while a stop is open, and resumes it later by the time it held |
| Forward recovery | `AskRecovery` out, `RecoveryDecided` in | After a pivot (or in a later run): `retry` and `retry_alt` run the handler again, `skip` ends the delivery, anything else records a stop and publishes `choreography.stopped` |
| Operators | `Delivered(choreography.resume)`, `Delivered(choreography.resolve)` | The first answer wins a stop and publishes its fact; a resume runs the handler again on the stored event, or publishes the request's `emit`; a loser gets `choreography.recovery_refused` |
| Nested saga | `HandlerSucceeded(pivoted=True)`, `HandlerFailed(stopped=True)` | A node whose saga reached its pivot announces it; one whose saga stopped stops |
| Joins | `Delivered` of a joined type, `window:<key>` timer | Each contribution is a run of its own; the one that completes the set runs the join's handler; its action, of the join's key, has 3.x's id; a window that ends first asks for compensation (`reason="join incomplete"`) |
| Restart | `Recovered` | Runs again the handlers at work, the recovery questions and the compensation at work, and schedules every timer again |

**The `WriteLog` shape.** `log_write` holds, each only when the transition writes it, the
operations of 3.x's `ParticipantState`: `events` (the `KernelStep` journal row, always
first once the transaction is known), `begin`, `actions` and `publish` (envelopes, in
order), `deliveries` (the event ids done for good), `deadline`, `claim_deadline`,
`suspend_deadline`, `resume_deadline`, `finish` (`completed` or `compensated`), `stops`
and `answers`, and the joins' `contributions`, `windows` and `joins_done`. The shell
applies them to the participant's state: the storage format does not change.

**What stays in the shell.** The delivery's claim and lease across replicas, tenancy and
quotas (section 10, answer 5; the caps are fixed in the plan), signature checks before a
delivery is admitted, the blueprint's stamp and the trace context on what goes out, the
role's checks that raise into the handler (`check_emit`, a handler that must emit), the
metrics (counted from `Observe`), and the event without a transaction id, which no
participant state records.

**Where the kernel differs from 3.x.** A claimed deadline stays claimed, where 3.x's claim
is a lease that another replica may take once it ends; a stop's id is derived, not random;
a stop notice of a node does not carry `nested_saga_id` yet. The published events are
3.x's otherwise, payloads included.

The corpus is `tests/conformance/participant/` (`"kernel": "participant"` in each
scenario), one scenario per flow above, with a restart while each kind of timer, a
handler or a recovery question is pending. `tests/conformance/test_participant.py` runs
the harness's assertions on it, and the from-log rebuild of #1119
(`participation_from_log`, `replay_participant_log`) after every input.

## The asyncio shell

`sagaz/core/decorators/_kernel_shell.py` runs `Saga.run()` on `step()`. **Since v3.2.0 it
is the default.** `SAGAZ_KERNEL=0` in the environment, or `_kernel_shell = False` on a saga
class, runs `Saga.run()` on the 3.x engine instead: the way back for 3.2, while the 3.x
engine is still there. `SAGAZ_EXPERIMENTAL_KERNEL`, the 3.1 switch, is read when
`SAGAZ_KERNEL` is not set: `1` changes nothing, `0` picks the 3.x engine.

The shell resolves the saga's settings into a `SagaPlan` when the run starts
(`_kernel_plan.py`), then feeds the kernel one event at a time, at the wall clock clamped
to the state's last instant. Of each transition it first writes the `WriteLog`
(`_kernel_log.py`), then runs the commands: steps and compensations run as tasks on a
copy of the context, forward recovery handlers on the live one (`_kernel_effects.py`),
hooks inline on a copy, and timers as tasks
that wait: a backoff wait sleeps, as 3.x's does, and a timeout or the deadline fires from
the loop, as `asyncio.wait_for`'s does. A cancelled step is awaited until it stopped. The
shell keeps the live context, the reached pivots and the taint as the 3.x engine does,
calls the listeners with the live results and errors (`_kernel_ending.py`), and raises
the same `SagaFailedError`. The clock, the run's id, the tasks and the pauses come from
`sagaz/core/decorators/_loop.py`, which the 3.x engine uses too.

What the shell does around the kernel, as 3.x does it:

- **Cancellation** (#969): cancelling the task that runs `Saga.run()` feeds the kernel
  `RunCancelled`, then drives the compensation where no cancellation interrupts it, and
  raises `CancelledError`. The listeners get a `SagaFailedError` caused by a
  `SagaCancelledError`.
- **Idempotency keys** (#569): a keyed step claims its key before its first attempt; a
  key that completed gives its stored result without running the step, one in doubt
  fails it (`unstarted`, not retried). The key is stored with the result, freed when
  the step fails for good or is compensated.
- **Regions** (ADR-034): a step whose region is not home runs through the
  `MultiRegionCoordinator`; its events carry `metadata.region`, its activities `region`.
- **The saga log** (`_kernel_record.py`): the outbox messages a `Publication` selects are
  queued in the transition's `LogWrite` (#703); a rerun (`allow_rerun`) starts the
  stored transaction again at its version, and its derived ids count on from the events
  the transaction has; a refused write follows #688 (see the divergences).
- **Replay snapshots** (#544): before a step's first attempt, after a step completed,
  before a failed run's compensation and listeners, and before `on_saga_complete`.

**What it does not run yet.** A replay, `run_from_snapshot`, runs on the 3.x engine
whatever the switch says (`shell_refusal`): it adopts the steps the snapshot completed,
and the kernel has no input that starts a saga with steps done. Adopting them needs a
`Start` field the journal records, so that the log still rebuilds the state.

**The gate.** `tests/unit/kernel_shell/test_side_by_side.py` runs 46 sagas on both
engines, each on its own in-memory saga log, and compares the outcome (with the notes
of the error), the listener calls of each step and the saga-log rows through
`canonical_value`. Ids, times, durations, `sequence`, `recorded_at`, `version` and
`updated_at` are left out, and so are the kernel's `KernelStep` journal rows. It runs 30
of them on the step chart too, and compares the chart's last configuration and the
states each step and the lifecycle pass through. The sagas of
`tests/unit/kernel_shell/_coverage.py` also compare the outbox messages, the replay
snapshots and the idempotency key record, and most of them rebuild from the log
(`test_rebuild_from_log.py`). The parallel sagas that cancel a level's steps block those
steps until they are cancelled, so no completion can race the failure under load.

**Known divergences.**

- A step that completes after it was cancelled (a timeout, a failed sibling) is stale: the
  kernel ignores it. The 3.x engine could count it when the completion won the race.
- The kernel writes a transition's rows in one write, so the transaction's `version`
  counts fewer status changes.
- The kernel writes a `KernelStep` journal row per transition, which the 3.x engine does
  not write. `SagaLogStore.events()` lists them; the event-store view
  (`SagaLogEventStore.load_stream`), `sagaz event-log` and the monitor leave them out,
  and snapshots count without them, as 3.x does. Each takes a log position, so a saga's
  event `sequence` numbers are not 1..n.
- A write the saga log refuses, when recording is required, follows #688: one with
  `SagaStarted` or `SagaCompleted` raises `SagaPersistenceError`; one with a step's
  `StepExecuted` fails that step (`returned`: it is compensated, its result stays in
  the context); any other is logged and added as a note to the `SagaFailedError`, and
  the run goes on. As a transition's rows are one write, a refused write loses all of
  them, `SagaPersistenceError.phase` names every event of the write, and a write that
  holds the last step's `StepExecuted` and `SagaCompleted` fails the step, where 3.x
  raises. Under the step chart a step's start is written with `SagaStarted` or with the
  previous step's `StepExecuted`, so a refused start never lets the step run. A
  refused write during compensation loses its journal row, so that log does
  not rebuild the state.
- A rerun's log holds the rows of the run before it, so the state does not rebuild from
  it yet; a rerun of a run whose writes were refused could derive an id it already
  used.
- A parallel level's compensations start in declaration order before any of them runs,
  so the listener calls of different steps interleave differently.
- The shell takes a snapshot of the run's summary at the same event counts as 3.x, but
  reads the stream back to build it, so a snapshot costs one read of the stream.
- The kernel moves the step chart once per transition, so it passes over configurations
  the 3.x engine shows between two events: a step `compensated` in the transition that
  ends the saga, the steps of a level one at a time. The states are the same, in the same
  order. At `on_step_enter` the kernel's step is already `executing`.
- A stale completion's in-place changes are merged, though the kernel ignores its result:
  `HookReturned` carries no attempt. The 3.x engine merges them too, when the step returns.

## Derived ids

`derive_id(transaction_id, participant, counter)` is `uuid5` over the three values, in the
fixed namespace `SAGAZ_NAMESPACE`. Event ids are unique across a saga log, and two
tenants may run the same saga_id, so the shell mints them for `<participant>@<tenant>`
outside the default tenant. `mint_id(state, participant)` returns the next id and
the state with `next_id` counted. The kernel may use `uuid5` but never `uuid1` or `uuid4`.

## The conformance harness

`tests/conformance/harness.py` runs a kernel through the assertions of ADR-046 section 6
that hold without a shell:

1. **Replay**: folding a scenario's `(now, event)` inputs gives the recorded states and
   commands, byte for byte.
2. **Restart**: stopping after any input, then going on from the persisted state, or from
   the state rebuilt by folding the recorded prefix, gives the same trace.
3. **Hash seed**: the traces are the same bytes under `PYTHONHASHSEED` 0 and 1, each in
   its own interpreter.

A scenario is a JSON file: a plan and a list of steps, each with `now`, `event`, and the
expected `state` and `commands`, one line each. `"kernel": "participant"` marks a
participant's scenario. A toy kernel and its scenarios
(`tests/conformance/toy/`) prove the harness works, including kernels that break each
assertion on purpose. The orchestration kernel's corpus is
`tests/conformance/orchestration/`, one scenario per flow of the table above. To write a
scenario, list its inputs, then let the kernel fill in the expected values, and read them
before committing:

```bash
python -m tests.conformance.harness record tests.conformance.kernels:orchestration path/to/scenario.json
python -m tests.conformance.harness record tests.conformance.kernels:participant path/to/scenario.json
```
