# The saga kernel (experimental)

[ADR-046](adr/adr-046-deterministic-saga-kernel.md) moves the saga engine's decisions into
a pure kernel, `sagaz.kernel`, under an asyncio shell and an embedding shell. This page
describes the vocabulary the kernel has so far. It is for contributors.

!!! warning "Internal and unstable"
    Nothing under `sagaz.kernel` is part of the public API. The names are not in
    `sagaz.__all__`, and they may change or disappear in any 3.x release until the
    kernel drives `Saga.run()`. `Saga` uses them only behind the experimental switch
    described in [The asyncio shell](#the-asyncio-shell).

## What is there

| Phase | Issue | Contents |
|---|---|---|
| 1 | [#1116](https://github.com/brunolnetto/sagaz/issues/1116) | The pure helpers both engines share: step and compensation levels, backoff, retry classification, the lateness judgement |
| 2a | [#1117](https://github.com/brunolnetto/sagaz/issues/1117) | The types, the canonical serialization, derived ids and the conformance harness |
| 2b | [#1118](https://github.com/brunolnetto/sagaz/issues/1118) | The orchestration transitions of ADR-046 section 3: `step()` and its conformance corpus |
| 2b | [#1118](https://github.com/brunolnetto/sagaz/issues/1118) | The asyncio shell behind an opt-in switch, and its side-by-side comparison with the 3.x engine |
| 2 | [#1120](https://github.com/brunolnetto/sagaz/issues/1120) | Hooks, steps and compensations on a copy of the context: `CallHook` and `HookReturned` |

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
| Input events (`KernelEvent`) | `Start`, `StepSucceeded`, `StepFailed`, `StepCancelled`, `TimerFired`, `CompensationSucceeded`, `CompensationFailed`, `RecoveryDecided`, `OperatorResumed`, `OperatorResolved`, `Recovered`, `HookReturned` |
| Commands (`Command`) | `WriteLog`, `RunStep`, `CancelStep`, `RunCompensation`, `CancelCompensation`, `AskRecovery`, `ScheduleTimer`, `CancelTimer`, `CallHook`, `Notify` |

These are the orchestration names of ADR-046 section 3. The choreography events of
section 4 (`Delivered`, `HandlerSucceeded`, `HandlerFailed`) and the `RunHandler` command
come with the participant kernel (phase 3).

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
shell commits the write, then runs the effects. A transition that writes no row returns
`WriteLog({})`, and the shell skips it. An input the state does not expect changes
nothing but `last_now`: a completion of an attempt that no longer runs (it is *stale*,
section 10 answer 1), a timer that was cancelled or already fired, an answer to a saga
that is not stopped.

| Flow | Inputs | What the kernel does |
|---|---|---|
| Start | `Start` | Inserts the transaction, writes `SagaStarted`, schedules `deadline` if the plan has one, starts the first level |
| A level | `StepSucceeded` | Merges a JSON-object result into the context, taints a pivot's ancestors, writes `StepExecuted`; once no step of the level is at work, opens the next one, or completes |
| Retries | `StepFailed`, `TimerFired("retry:<step>:<n>")` | A failure that is not permanent, with retries left, waits `RetryPolicy.wait` on a `retry:` timer; the next attempt gets a new number |
| Timeouts | `TimerFired("timeout:<step>:<n>")` | `CancelStep`, then the attempt counts as failed with a `TimeoutError` |
| Failure strategies | `StepFailed`, `TimerFired("grace:<level>")` | `fail_fast` cancels the level's other steps at once, `wait_all` waits for them, `fail_fast_grace` schedules `grace:<level>` and cancels what still runs when it fires |
| Deadline | `TimerFired("deadline")` | Cancels every step at work; the saga fails with a `SagaTimeoutError` |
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

**The `WriteLog` shape.** `WriteLog.log_write` is plain JSON with up to four keys, each
present only when the transition writes it:

- `transaction`: the transaction to insert: `flow`, `status`, `started_at`, `context`;
- `status`: the status change: `status`, `expected_version`, `ended_at` (set for an end),
  `context` (`null` keeps the stored one);
- `events`: the lifecycle events, in order: `event_id`, `event_type`, `occurred_at`,
  `payload` (with `saga_name` and `metadata.attempt`, as the 3.x recorder writes it);
- `activities`: the step activities: `name`, `status`, `attempt`, `result`, `error`,
  `ended_at`, `duration_ms`.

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

**Left to later issues.** Timers and the id counter are not yet recorded as log events,
so the state cannot be rebuilt from the log alone
([#1119](https://github.com/brunolnetto/sagaz/issues/1119)); the kernel does not write
the step chart's configuration
([#1121](https://github.com/brunolnetto/sagaz/issues/1121)).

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

`HookReturned` writes no other saga-log row yet: the changes reach the log in the context
an end or a stop writes. Rebuilding the state from the log
([#1119](https://github.com/brunolnetto/sagaz/issues/1119)) needs a row for it.

## The asyncio shell

`sagaz/core/decorators/_kernel_shell.py` runs `Saga.run()` on `step()`. It is
**experimental and off by default**: `SAGAZ_EXPERIMENTAL_KERNEL=1` in the environment, or
`_kernel_shell = True` on a saga class, switches it on. The switch is not public API.

The shell resolves the saga's settings into a `SagaPlan` when the run starts
(`_kernel_plan.py`), then feeds the kernel one event at a time, at the wall clock clamped
to the state's last instant. Of each transition it first writes the `WriteLog`
(`_kernel_log.py`), then runs the commands: steps and compensations run as tasks on a
copy of the context, forward recovery handlers on the live one (`_kernel_effects.py`),
hooks inline on a copy, and timers as tasks
that wait: a backoff wait sleeps, as 3.x's does, and a timeout or the deadline fires from
the loop, as `asyncio.wait_for`'s does. A cancelled step is awaited until it stopped. The
shell keeps the live context, the reached pivots and the taint as the 3.x engine does,
calls the listeners with the live results and errors, and raises the same
`SagaFailedError`. The clock, the run's id, the
tasks and the pauses come from `sagaz/core/decorators/_loop.py`, which the 3.x engine
uses too.

**What it does not run yet.** A saga that uses one of these runs on the 3.x engine
whatever the switch says (`shell_refusal`): `allow_rerun` and `run_from_snapshot`, the
step chart (#1121), idempotency keys, regions, replay snapshots and
publication through the outbox.

**The gate.** `tests/unit/kernel_shell/test_side_by_side.py` runs 26 sagas on both engines,
each on its own in-memory saga log, and compares the outcome, the listener calls of each
step and the saga-log rows through `canonical_value`. Ids, times, durations, `sequence`,
`recorded_at`, `version` and `updated_at` are left out.

**Known divergences.**

- A step that completes after it was cancelled (a timeout, a failed sibling) is stale: the
  kernel ignores it. The 3.x engine could count it when the completion won the race.
- The kernel writes a transition's rows in one write, so the transaction's `version`
  counts fewer status changes.
- A result a step must not return (`result_problem`) is a failure of the step for the
  kernel; the 3.x engine compensates the step itself too.
- Cancelling the task that runs `Saga.run()` stops the shell without compensating; the
  3.x engine compensates, then raises `CancelledError` (#969).
- A write the saga log refuses stops the run when recording is required, during
  compensation too; the 3.x engine goes on compensating after a failed write.
- A parallel level's compensations start in declaration order before any of them runs,
  so the listener calls of different steps interleave differently.
- The shell takes a snapshot of the run's summary at the same event counts as 3.x, but
  reads the stream back to build it, so a snapshot costs one read of the stream.
- A stale completion's in-place changes are merged, though the kernel ignores its result:
  `HookReturned` carries no attempt. The 3.x engine merges them too, when the step returns.

## Derived ids

`derive_id(transaction_id, participant, counter)` is `uuid5` over the three values, in the
fixed namespace `SAGAZ_NAMESPACE`. `mint_id(state, participant)` returns the next id and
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
expected `state` and `commands`, one line each. A toy kernel and its scenarios
(`tests/conformance/toy/`) prove the harness works, including kernels that break each
assertion on purpose. The orchestration kernel's corpus is
`tests/conformance/orchestration/`, one scenario per flow of the table above. To write a
scenario, list its inputs, then let the kernel fill in the expected values, and read them
before committing:

```bash
python -m tests.conformance.harness record tests.conformance.kernels:orchestration path/to/scenario.json
```
