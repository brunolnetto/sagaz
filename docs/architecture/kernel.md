# The saga kernel (experimental)

[ADR-046](adr/adr-046-deterministic-saga-kernel.md) moves the saga engine's decisions into
a pure kernel, `sagaz.kernel`, under an asyncio shell and an embedding shell. This page
describes the vocabulary the kernel has so far. It is for contributors.

!!! warning "Internal and unstable"
    Nothing under `sagaz.kernel` is part of the public API. The names are not in
    `sagaz.__all__`, and they may change or disappear in any 3.x release until the
    kernel drives `Saga.run()`. `Saga` does not use them yet.

## What is there

| Phase | Issue | Contents |
|---|---|---|
| 1 | [#1116](https://github.com/brunolnetto/sagaz/issues/1116) | The pure helpers both engines share: step and compensation levels, backoff, retry classification, the lateness judgement |
| 2a | [#1117](https://github.com/brunolnetto/sagaz/issues/1117) | The types, the canonical serialization, derived ids and the conformance harness |
| 2b | [#1118](https://github.com/brunolnetto/sagaz/issues/1118) | The orchestration transitions of ADR-046 section 3 |

The kernel imports only itself and pure standard-library modules, and
`scripts/check_side_effects.py` counts no clock, id, sleep or scheduling site in it.
Tests enforce both (`tests/unit/test_import_layering.py`, `tests/unit/kernel/`).

## The signature

```python
step(plan: SagaPlan, state: KernelState, event: KernelEvent, now: datetime
     ) -> tuple[KernelState, tuple[Command, ...]]
```

`Step` is this signature as a `Protocol`. A step function is synchronous and reads only
its four arguments. `now` is an aware datetime; `check_now(state, now)` converts it to UTC
and refuses a naive value or one earlier than `state.last_now`.

## The values

Every value is a frozen dataclass. JSON payloads (the context, a step's result) are
frozen too: objects become read-only mappings, arrays become tuples. A value refuses a
field of the wrong type when it is built.

| Kind | Names |
|---|---|
| Plan | `SagaPlan`, `PlanStep`, `RetryPlan` |
| State | `KernelState`, `StepState`, `Failure`; `empty_state()` is the state before `Start` |
| Input events (`KernelEvent`) | `Start`, `StepSucceeded`, `StepFailed`, `StepCancelled`, `TimerFired`, `CompensationSucceeded`, `CompensationFailed`, `RecoveryDecided`, `OperatorResumed`, `OperatorResolved`, `Recovered` |
| Commands (`Command`) | `WriteLog`, `RunStep`, `CancelStep`, `RunCompensation`, `AskRecovery`, `ScheduleTimer`, `CancelTimer`, `CallHook`, `Notify` |

These are the orchestration names of ADR-046 section 3. The choreography events of
section 4 (`Delivered`, `HandlerSucceeded`, `HandlerFailed`) and the `RunHandler` command
come with the participant kernel (phase 3).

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
expected `state` and `commands`. A toy kernel and its scenarios
(`tests/conformance/toy/`) prove the harness works, including kernels that break each
assertion on purpose. To write a scenario, list its inputs, then let the kernel fill in
the expected values, and read them before committing:

```bash
python -m tests.conformance.harness record tests.conformance.toy:sequential path/to/scenario.json
```
