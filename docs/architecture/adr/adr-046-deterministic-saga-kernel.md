# ADR-046: A pure deterministic saga kernel under an asyncio shell and an embedding shell

## Status

**Accepted** | Date: 2027-01-01 | Accepted: 2027-01-01 | Priority: Medium | Target: 3.x (additive; no change to the public API or the storage format)

**Phase 2 shipped in v3.2.0:** the orchestration kernel (`sagaz.kernel.step()`) drives
`Saga.run()` through the asyncio shell by default; `SAGAZ_KERNEL=0` goes back to the 3.x
engine ([kernel.md](../kernel.md#the-asyncio-shell)). The embedding shell and the
participant kernel (phase 3) are still to come.

Design of [#1110](https://github.com/brunolnetto/sagaz/issues/1110). This ADR decides the
shape of the kernel, where each side effect goes, the conformance test and the migration
order. The code is later work on the same issue.

Every name this ADR introduces is **proposed** and does not exist in Sagaz 3.0.1:
`sagaz.kernel`, `SagaPlan`, `KernelState`, `step()`, the event and command classes of
sections 3 and 4, the asyncio shell's and the embedding shell's classes, and
`scripts/check_side_effects.py`. Names written without that mark exist today.

## Context

### The host that cannot use Sagaz

[SOSE](https://github.com/brunolnetto/sose) is a deterministic simulator. Its clock is an
input (`SimulationClock` in `src/sose/core/clock.py` advances a logical `now` per tick).
Future work is durable data: a `ScheduledWork` row has `due_at`, `priority` and
`sequence`, and the host runs what is due in that order. Its persistence port is
synchronous (`PersistenceCore.transaction()` yields a `UnitOfWorkCore`, SOSE ADR-0022).
A crashed run must produce the same bytes as an uncrashed one.

SOSE issue #1052 drafts SOSE's ADR-0024, compensable steps on logical time. Its audit of
Sagaz 3.0.0 rejected Sagaz as the runtime, for three reasons:

- **Determinism.** Ids are `uuid4`; timestamps and retry sleeps use the wall clock. There
  is no injectable clock or id source.
- **Execution.** The engine is async-first, with no step or tick API.
- **Storage.** The saga log owns its schema and connections. It cannot join SOSE's
  transaction or its frozen persistence core.

#1110 adds a fourth: the order of events can depend on asyncio's task scheduling.

### What the code does today

A script counts the side-effect call sites in `sagaz/`. It parses each module with `ast`,
so comments, docstrings and strings do not count. The categories:

- **clock**: `datetime.now`, `utcnow`, `date.today`, `time.time`, `time.monotonic`,
  `time.perf_counter` and `loop.time()`;
- **ids**: `uuid1`, `uuid4`, `secrets.*`, `random.*` and `os.urandom`;
- **indirect**: calls to local helpers (`_now()`, `utcnow()`, `_new_id()`) and dataclass
  fields such as `field(default_factory=_now)`, which read the clock or mint an id
  whenever a record is built without that field;
- **sleep**: `asyncio.sleep`, `asyncio.wait_for`, `asyncio.timeout` and
  `loop.call_later`;
- **sched**: `asyncio.gather`, `create_task`, `ensure_future`, `wait`, `shield` and
  `asyncio.Queue`;
- **storage** and **broker**: awaited method calls on a receiver whose name says store
  (`storage`, `saga_log`, `pool`, `conn`, `redis`...) or broker (`bus`, `producer`,
  `channel`, `kafka`...).

The first five are exact for the names listed. The last two are a heuristic on receiver
names, and undercount I/O reached through helpers.

Counts on `develop` at 3.0.1, by package:

| Package | clock | ids | indirect | sleep | sched | storage | broker |
|---|---:|---:|---:|---:|---:|---:|---:|
| core/storage | 98 | 3 | 8 | 3 | 0 | 366 | 0 |
| choreography | 17 | 8 | 10 | 9 | 6 | 8 | 23 |
| core/outbox | 14 | 3 | 0 | 9 | 10 | 15 | 11 |
| core/decorators | 12 | 3 | 0 | 7 | 9 | 24 | 0 |
| integrations | 11 | 1 | 0 | 4 | 3 | 10 | 4 |
| cli | 5 | 3 | 0 | 1 | 1 | 7 | 5 |
| core/replay | 5 | 3 | 0 | 0 | 0 | 9 | 0 |
| core (top-level modules) | 3 | 4 | 4 | 3 | 4 | 2 | 0 |
| core/triggers | 1 | 3 | 0 | 3 | 5 | 2 | 1 |
| core/listeners | 7 | 0 | 0 | 2 | 1 | 1 | 1 |
| core/regions | 2 | 3 | 0 | 1 | 1 | 0 | 5 |
| core/context | 2 | 3 | 0 | 0 | 0 | 4 | 1 |
| core/execution | 4 | 1 | 1 | 3 | 1 | 0 | 0 |
| core/strategies | 0 | 0 | 0 | 1 | 8 | 0 | 0 |
| visualization | 3 | 3 | 0 | 0 | 1 | 1 | 1 |
| deployment | 2 | 0 | 0 | 1 | 0 | 4 | 1 |
| core/tenant | 1 | 0 | 0 | 0 | 0 | 5 | 0 |
| testing | 0 | 4 | 0 | 1 | 0 | 0 | 0 |
| versioning | 1 | 0 | 0 | 0 | 0 | 3 | 0 |
| core/hooks | 0 | 0 | 0 | 0 | 0 | 3 | 0 |
| observability | 1 | 0 | 0 | 1 | 1 | 0 | 0 |
| core/compliance | 1 | 0 | 0 | 0 | 0 | 0 | 0 |
| **Library total** | **190** | **45** | **23** | **49** | **51** | **464** | **53** |
| examples, demonstrations | 121 | 126 | 0 | 566 | 3 | 29 | 14 |

The "about 340 call sites" of #1110 holds for the library: clock, ids, sleep and sched add
up to 335 direct sites, plus 23 indirect ones. Counting only the clock and id reads that
#1110 names gives 235 direct sites, or 482 with the examples. The examples' sleeps and
random draws simulate work and failures; they are not part of the engine.

The sites are not spread evenly. Grouped by what the code does:

| Group | clock | ids | indirect | sleep | sched | storage | broker |
|---|---:|---:|---:|---:|---:|---:|---:|
| Engine: orchestration and choreography decisions | 30 | 10 | 8 | 17 | 23 | 24 | 8 |
| Shell-side library: storage adapters, outbox, workers, CLI, integrations | 160 | 35 | 15 | 32 | 28 | 440 | 45 |

"Engine" is `core/decorators`, `core/execution`, `core/strategies`, the engine modules of
`core` (`_backoff`, `_bus`, `_cancellation`, `_poller`, `_shared_deadline`, `events`,
`retry`) and `choreography` without its buses, signing, map, tracker, registry and
manifests. About 120 sites sit on the decision path. The rest already live in what this
ADR calls a shell.

Reading the engine sites found four hazards that a count does not show:

1. **Hash-seed order.** `SagaExecutionGraph._get_zero_in_degree_nodes`
   (`core/execution/graph/_ordering.py`) builds a compensation level by iterating a
   `set[str]`. String hashing is randomized per process, so the order of a level changes
   between runs. Five independent executed steps gave five different orders under
   `PYTHONHASHSEED` 0 to 4. The engine's `_compensate` (`decorators/_compensating.py`)
   starts each level's compensations in that order. The order of their listener calls and
   log writes within a level varies with it.
2. **Completion-order merge.** A parallel level runs its steps as tasks
   (`decorators/_parallel.py`). Each step's result is merged into the shared context when
   that step ends (`context.update(result)` in `_execution.py`). Two steps that return the
   same key leave the value of the one that finished last.
3. **Store-assigned values.** The saga log numbers events per transaction and stamps
   `recorded_at` itself. PostgreSQL uses the database's `now()`
   ([Time axes](../../reference/time-axes.md)). These values come from outside Python.
4. **No retry jitter.** `RetryPolicy.wait` and `_backoff.delay` are deterministic. The
   library draws no random numbers outside `testing/chaos.py`, which takes a seeded
   `random.Random`. #1110 mentions jitter; nothing needs a random source today.

Three components already take an injected clock: `core/regions/_registry.py`
(`clock=time.monotonic`), `choreography/registry.py` (`clock=_now`) and
`integrations/iceberg_metrics.py`. `DeadlineWatcher.expire(now=None)` takes `now`.
`choreography/_lateness.utcnow()` exists so tests can patch it.

### Established theory this ADR relies on

These ideas are not Sagaz's and are cited as they are:

- **Functional core, imperative shell** (Bernhardt, 2012). Decisions live in pure
  functions over values; a thin shell performs the I/O they ask for. Ports and adapters
  (Cockburn, 2005) name the same boundary from the shell's side.
- **Sans-I/O protocols** (the `sans-io` documentation; `h11`, `h2`). A protocol state
  machine consumes bytes and events, and returns bytes and events, with no sockets and no
  event loop. The same machine then runs under asyncio, trio or threads.
- **The Elm architecture** and the **decider** pattern of functional event sourcing
  (Chassaing, 2021). `update : Msg -> Model -> (Model, Cmd Msg)` and
  `decide`/`evolve` are the signature #1110 proposes. State can be rebuilt by folding the
  recorded events.
- **Deterministic simulation testing** (Wilson, 2014; Zhou et al., 2021, on
  FoundationDB). When time, randomness and I/O are inputs, a seed reproduces any run, and
  a simulator can explore interleavings and faults at will.
- **Durable execution by replay** (Temporal's workflow model). Workflow code must be
  deterministic so that a history replays to the same decisions.
- **Event time and processing time** (Akidau et al., 2015). A deadline is judged on one
  axis or the other, with an allowed lateness. Sagaz already follows this
  ([Time axes](../../reference/time-axes.md)).
- **Sagas** (Garcia-Molina and Salem, 1987) and the **transactional outbox**. State and
  outgoing messages are committed in one transaction, then relayed.

## Decision

### 1. One pure kernel, two shells

Sagaz gets a kernel: a pure function from a state, an input event and an instant to a new
state and a list of commands.

```python
# proposed: sagaz/kernel/_step.py
def step(plan: SagaPlan, state: KernelState, event: KernelEvent, now: datetime
         ) -> tuple[KernelState, tuple[Command, ...]]: ...
```

- `plan` is the saga's definition as data: steps, `depends_on`, pivots, timeouts, retry
  policies as numbers, compensation settings and the failure strategy. The functions
  stay in the shell, referenced by step id. A choreography participant's plan is its
  role in the blueprint, which ADR-044 already makes data.
- `state`, `event` and every command are immutable values that serialize to canonical
  JSON (section 6).
- `now` is an aware UTC `datetime`. The kernel refuses a naive one, and refuses a `now`
  earlier than the last one it saw for the transaction. The asyncio shell clamps its
  wall clock to that value before it calls `step()`.
- The kernel is synchronous. It does not import `asyncio`, `time`, `random` or
  `secrets`, and does not call `datetime.now` or `uuid4`. A test enforces this on
  `sagaz/kernel/` with the AST rules of the inventory script
  (`scripts/check_side_effects.py`, proposed). It also refuses iteration over a `set`
  without `sorted()`.

Two shells drive it:

- **The asyncio shell** is today's behaviour. It reads the wall clock, mints root ids with
  `uuid4`, runs steps and handlers as tasks, writes through `SagaLogStore` and publishes
  through the outbox. `Saga.run()`, `ChoreographyEngine` and the rest of the 3.x API
  become this shell.
- **The embedding shell** serves a host such as SOSE. The host passes `now`, runs the
  commands in its own transaction, and stores timers as its own scheduled work. Its API
  is synchronous and has no event loop.

### 2. Where each side effect goes

Every site of the inventory lands in one of three places:

| Side effect | Today | In the kernel design |
|---|---|---|
| Reading the clock for a decision: lateness, deadlines, backoff | `datetime.now`, `utcnow()` in `_lateness.py`, `_deadlines.py`, `_transaction.py` | **Kernel input**: `now` |
| Durations (`duration_ms`, step ledger) | `time.monotonic`, `time.perf_counter` in `_execution.py`, `_step_ledger.py`, `_dispatch.py` | **Kernel input**: differences of `now`, in integer microseconds |
| Timestamps a record carries (`occurred_at`, `started_at`, `ended_at`) | `default_factory=_now` in `storage/saga_log/_model.py`, `core/events.py`, `core/_bus.py` | **Kernel input**: the kernel fills each from `now` |
| Timestamps only a store keeps (`updated_at`, `claimed_until`, health, stats) | 98 sites in `core/storage` | **Shell** |
| The id of a new saga or transaction | `uuid4` in `_execution.py`, `orchestrator.py`, `choreography/_begin.py` | **Shell**, passed in the `Start` event |
| Ids minted during a run: event ids, activity ids, outbox message ids | `_new_id()`, `default_factory=lambda: str(uuid4())` | **Kernel**: derived (section 5) |
| Secrets and nonces: tokens, AEAD nonces, signing key ids | `secrets.token_urlsafe`, `os.urandom`, `uuid4` in `signing.py` | **Shell**; never derived |
| Randomness such as jitter | none outside `testing/chaos.py` | **Kernel**: derived from a seed, if added later |
| Step and compensation timeouts, saga deadline, grace period, retry waits | `asyncio.wait_for`, `asyncio.timeout`, `asyncio.sleep` in `_attempts.py`, `_deadline.py`, `_parallel.py`, `_compensation_runner.py`, `choreography/_attempts.py` | **Command**: `ScheduleTimer(key, due_at)` and `CancelTimer(key)`; the host answers with `TimerFired(key)` |
| Running a step, a compensation, a handler, a hook, a recovery handler | awaited user functions | **Command**: `RunStep`, `RunCompensation`, `RunHandler`, `CallHook`, `AskRecovery`; the outcome returns as an event |
| Writing the saga log | `SagaLogStore.write(LogWrite)`, several times per step | **Command**: one `WriteLog` per transition, committed with the state |
| Publishing an event | `LogWrite.publish` (outbox), bus calls | **Command**: inside `WriteLog.publish`; the relay stays a shell |
| Parallelism: levels, fail-fast cancellation | `ensure_future`, `asyncio.wait`, `gather`, `core/strategies` | **Command** for each start and cancel; the shell decides how to run them |
| Delivery claims and leases, run leases, trigger slots, quota slots | `claim_delivery(lease)`, `_run_lease.py`, `triggers/_limits.py`, `tenancy.transaction(wait=True)` | **Shell**: concurrency control between processes |
| Pollers, workers, relays, CDC, brokers, CLI, UI | `_poller.py`, `outbox/worker.py`, `recovery_worker.py`, `buses/*` | **Shell** |
| Listeners and metrics | `notify(...)` with a timeout, Prometheus counters | **Command** `Notify` for listeners; metrics stay in the shell, counted from commands |

Two rules follow:

- **A decision reads only its inputs.** Everything the kernel needs to decide comes from
  `plan`, `state`, `event` or `now`. Retry classification is an example. The shell
  applies `RetryPolicy.is_permanent(error)` to the live exception and passes
  `permanent` and `retry_after` in `StepFailed`. The kernel then computes the wait with
  the existing pure `RetryPolicy.wait` arithmetic.
- **Effects run after the commit.** The shell persists the new state and the commands in
  one transaction, then executes the effect commands. This is the outbox discipline
  ADR-041 already applies to publishing. A crash between the two leaves the commands
  pending. On restart, the shell feeds the kernel a `Recovered` event and the kernel
  re-emits what is outstanding, as `RecoveryWorker` resumes sagas today.

### 3. Orchestration as transitions

The kernel state of an orchestrated saga (proposed shape):

```python
@dataclass(frozen=True)
class KernelState:
    transaction_id: str
    status: str                        # a SagaStatus value
    version: int                       # the saga log's expected_version
    last_now: datetime
    context: Mapping[str, JSON]
    steps: Mapping[str, StepState]     # step id -> status, attempt, started_at, pivot, tainted
    level: int                         # index into the plan's levels
    timers: frozenset[str]             # keys of the timers scheduled and not cancelled
    failure: Failure | None            # the first failure, in declaration order
    next_id: int                       # the counter of section 5
```

The input events: `Start(transaction_id, context)`, `StepSucceeded(step, attempt,
result)`, `StepFailed(step, attempt, error_type, message, permanent, retry_after)`,
`StepCancelled(step, attempt)`, `TimerFired(key)`, `CompensationSucceeded(step)`,
`CompensationFailed(step, ...)`, `RecoveryDecided(step, action, data)`,
`OperatorResumed(...)`, `OperatorResolved(...)` and `Recovered()`.

The commands: `WriteLog(log_write)`, `RunStep(step, attempt)`, `CancelStep(step,
attempt)`, `RunCompensation(step, attempt)`, `AskRecovery(step, error)`,
`ScheduleTimer(key, due_at)`, `CancelTimer(key)`, `CallHook(hook, step)` and
`Notify(listener_event, ...)`.

**A sequential saga whose second step fails.** Steps `reserve` then `charge`, a 30 s
timeout, no retries; `charge` fails permanently:

| now | event | commands |
|---|---|---|
| t0 | `Start("tx-1", {...})` | `WriteLog(transaction, SagaStarted, reserve executing)`, `RunStep(reserve, 0)`, `ScheduleTimer("timeout:reserve:0", t0+30s)` |
| t1 | `StepSucceeded(reserve, 0, {"hold": "h9"})` | `CancelTimer("timeout:reserve:0")`, `WriteLog(reserve completed, context, charge executing)`, `RunStep(charge, 0)`, `ScheduleTimer("timeout:charge:0", t1+30s)` |
| t2 | `StepFailed(charge, 0, permanent=True)` | `CancelTimer(...)`, `WriteLog(charge failed, status compensating)`, `RunCompensation(reserve, 0)` |
| t3 | `CompensationSucceeded(reserve)` | `WriteLog(reserve compensated, status rolled_back)` |

The `WriteLog` rows must be the rows the 3.x engine writes today: the same events,
activities, step chart values and snapshots. They arrive in fewer writes.

**A timeout and a retry.** If `TimerFired("timeout:reserve:0")` arrives while attempt 0
runs, the kernel treats it as a failure of that attempt. It returns `CancelStep(reserve,
0)`, records the failure, and schedules `retry:reserve:1` at `now` plus the backoff. A
`StepSucceeded(reserve, 0)` that arrives after the cancellation is stale. The kernel
records it and does not run the step on, as a cancelled step is not completed today. The
saga deadline of `within()` is a timer too (`deadline`). Its key tells it from a step's
timeout, where the code now asks `timer.expired()`.

**A parallel level with `FAIL_FAST_WITH_GRACE`.** After `a`, steps `b` and `c` form one
level; the grace is 2 s:

| now | event | commands |
|---|---|---|
| t1 | `StepSucceeded(a, ...)` | `WriteLog(...)`, `RunStep(b, 0)`, `RunStep(c, 0)` and their timeout timers, in declaration order |
| t2 | `StepFailed(c, 0, permanent=True)` | `WriteLog(c failed)`, `ScheduleTimer("grace:1", t2+2s)` |
| t3 | `StepSucceeded(b, 0, ...)` | `CancelTimer("grace:1")`, `WriteLog(b completed, status compensating)`, then the compensation of level `[b]`, then of `[a]` |

If `grace:1` fires first, the kernel emits `CancelStep(b, 0)` and compensates only what
completed. The error is the first failure in declaration order, as `run_level` raises
today. `WAIT_ALL` emits no grace timer, and `FAIL_FAST` cancels at once.

This settles the two ordering hazards of the Context. A compensation level is sorted by
declaration order, not by set iteration. A step's result merges into the context when its
`StepSucceeded` is applied, in the order the events arrive. The merge is deterministic for
a given sequence of events. Under asyncio that sequence is the completion order; it is
recorded, not controlled (section 7).

**Pivots and forward recovery (ADR-023, #570).** `StepSucceeded` for a pivot taints its
ancestors in `state.steps`, as `_propagate_taint_from_pivot` does. A later `StepFailed`
finds a completed pivot and emits `AskRecovery(step, error)` instead of compensating. The
shell calls the step's `@forward_recovery` handler and returns `RecoveryDecided(action)`:

- `RETRY` and `RETRY_WITH_ALTERNATE` schedule the next attempt, the second with its data;
- `SKIP` marks the step `skipped` and opens the next level;
- `COMPENSATE_PIVOT` compensates the pivot and what followed it;
- `MANUAL_INTERVENTION` sets `forward_recovery` and emits nothing to run.

In `forward_recovery` the state waits for `OperatorResumed` or `OperatorResolved`. Of two
answers, the first in the sequence wins and the second is refused. The asyncio shell keeps
the saga log's version check: a write with a stale `expected_version` fails with
`ConcurrencyError`, and the shell reloads the state and delivers the event again.

### 4. Choreography as transitions

A choreography participant (ADR-029, ADR-044, ADR-045) runs one kernel instance per
participant and transaction. Its state holds:

- the actions it recorded, in order;
- the pivot notices it received;
- its deadline, if it owns one: axis, `event_due_at`, `due_at`;
- its tombstones, `compensated` or `completed`;
- its stops, with their answers;
- the event ids it has handled.

Its input events are `Delivered(envelope)`, `HandlerSucceeded(emitted)`,
`HandlerFailed(...)`, `CompensationSucceeded`/`Failed`, `RecoveryDecided`, `TimerFired`
and `Recovered`. Operator requests and control events (`choreography.compensate`,
`.pivoted`, `.resume`...) arrive as `Delivered` envelopes, as on the bus today.

`Dispatcher._business` (`choreography/_dispatch.py`) already decides in a fixed order,
with one clock read (`seen = arrival(event)`). In the kernel, the arrival time is `now`:

1. a duplicate event id: nothing (today `claim_delivery` returns `False`);
2. the transaction is compensated: refuse;
3. late: `event.created_at >= event_due_at`, or `now >= due_at` for an event-time
   deadline. Refuse, and if this participant owns the deadline, publish
   `choreography.compensate` with `reason="late event"`;
4. completed: refuse unless `act_after_completion`;
5. otherwise `RunHandler(event)`, plus a timeout timer.

`HandlerSucceeded` returns `WriteLog(action recorded, publish=[emitted envelopes])`. Each
emitted envelope gets a derived `event_id`, `created_at = now`, and the causation,
lineage and deadline that `caused_by` copies today.

**An event-time deadline.** Participant `orders` begins with `deadline=10 s`,
`DeadlinePolicy(axis="event", allowed_lateness=5 s)`:

| now | event (at `orders`) | commands |
|---|---|---|
| t0 | `Start("tx-7", ...)` | `WriteLog(begin, deadline{event_due_at: t0+10s, due_at: t0+15s}, publish=[order.created])`, `ScheduleTimer("deadline", t0+15s)` |
| t0+12s | `Delivered(payment.done, created_at=t0+9s)` | on time: concluded before the deadline, arrived within the lateness. `RunHandler(...)` |
| t0+15s | `TimerFired("deadline")` | if no completion concluded before `event_due_at`: `WriteLog(claim deadline, publish=[choreography.compensate(reason="deadline exceeded")])` |

A processing-time deadline is the same timer with `event_due_at` unset: the owner alone
judges it, on its own `now`, as the time-axes contract says. The `DeadlineWatcher` poll
becomes the asyncio shell's way to deliver `TimerFired`. An embedding host stores the
timer as a `ScheduledWork` with the same `due_at`.

**Forward recovery (ADR-045).** A handler that fails after a pivot notice emits
`AskRecovery`. `MANUAL_INTERVENTION` records a stop and publishes `choreography.stopped`,
and suspends the deadline at `now`. A `choreography.resume` answers the stop; its
`resumed(deadline, at=now)` arithmetic is already pure (`state/_base.py`).

### 5. Ids without a generator

#1110 proposes an injected id generator. A generator has a position, and a restart must
restore it, so the position is state anyway. The kernel therefore derives ids from state:

```python
# proposed
event_id = str(uuid5(SAGAZ_NAMESPACE, f"{transaction_id}/{participant}/{state.next_id}"))
```

`next_id` grows by one for each id minted and is part of the state. The result is a
UUID string, the format the saga log stores today. Only the root id comes from outside:
the caller's `saga_id`, or the asyncio shell's `uuid4`, or the host's id derived from its
seed, scope and key. Secrets, nonces and key ids are never derived (section 2).

A `saga_id` names one transaction: a second run under it raises
`SagaAlreadyExistsError` (`decorators/_durability.py`). A resume continues the stored
state, so its counter continues and the ids do not repeat.

### 6. The conformance test

**Canonical form.** A state, an event or a command list serializes as the envelope
signature already does (`signing.canonical_bytes`): `canonical_value` from
`sagaz.core.storage.canonical`, then
`json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`, encoded as
UTF-8. The kernel adds `allow_nan=False` and four rules:

- datetimes are aware and in UTC; `canonical_value` writes them as ISO 8601;
- durations are integer microseconds, never floats;
- sets become sorted lists; commands keep their emission order;
- the state carries `"kernel": 1`, the version of its shape.

User payloads pass through `json_safe`, as the saga log's codec does.

**The trace.** A trace is a list of `(now, event, state_bytes, commands_bytes)`.
A scenario is a plan plus its `(now, event)` inputs, stored as JSON under
`tests/conformance/` (proposed).

**The assertions.**

1. **Replay.** Folding a scenario's inputs through `step()` gives the recorded trace, byte
   for byte.
2. **Both shells.** The asyncio shell and the embedding shell each run every scenario
   against a scripted environment. Step outcomes come from the scenario, and the clock
   returns the scenario's `now` values. Both must hand `step()` the same inputs and
   obtain the same trace.
3. **Record and replay.** A run of the asyncio shell with the real clock and real task
   scheduling records its trace. The embedding shell, replaying that trace's inputs,
   produces the same bytes.
4. **Restart.** Stopping after any input k, persisting, reloading from the store and
   continuing gives the same trace as an uninterrupted run. This is the property SOSE
   needs.
5. **Hash seed.** The suite runs under two `PYTHONHASHSEED` values and compares traces.

The corpus covers at least:

- the four flows of sections 3 and 4;
- each `ParallelFailureStrategy`;
- a retry after a timeout;
- each `RecoveryAction`;
- a processing-time and an event-time deadline, with a late event at exactly `due_at`;
- a stale completion after a cancellation;
- two operators answering one stop.

### 7. Ordering

The kernel is deterministic for a given sequence of inputs. It does not make the sequence
deterministic. The rules:

- **Decisions compare instants, not positions.** A completion arriving at or after
  `due_at` is late whether the host delivers it before or after `TimerFired` with the
  same `now`. Ties resolve on the instant.
- **Commands keep declaration order.** `RunStep` for a level, the compensations of a
  level and `Notify` calls are emitted in the plan's declaration order.
- **Simultaneous timers fire in `(due_at, key)` order.** This matches SOSE's
  `(due_at, priority, sequence)`. An embedding host may add its own priority.
- **The asyncio shell's order is real.** Which parallel step finishes first is a fact of
  the run. The shell records it through the saga log, and a replay reproduces it
  (assertion 3). It cannot be predicted, and this ADR does not try.

### 8. Storage: a port, same format

The kernel never calls a store. A transition's persistence is its `WriteLog` command, a
`LogWrite` as ADR-041 defines it: transaction, status change, events, activities,
deadline, cleared deadlines, outbox messages, guard and claims, applied atomically.

- The asyncio shell passes it to `SagaLogStore.write()`, on the current backends,
  unchanged.
- The embedding shell maps it onto the host's unit of work. SOSE decides what to keep:
  its ADR-0024 draft exports facts only, with no saga-log tables.

The state is rebuilt by folding the log's events (the decider's `evolve`), so it needs no
new table. Attempt numbers are in `Activity.attempt`, and `next_id` follows from the ids
already minted. If a field cannot be rebuilt this way, it goes in a reserved key of the
snapshot's JSON state, with no schema change (open question 3).

The store keeps assigning `sequence` and `recorded_at`. The kernel never reads
`recorded_at`; lateness uses the event's `created_at` and the arrival `now`. The trace
comparison leaves out these two store-assigned fields.

### 9. Migration within 3.x

"3.x" here means Sagaz 3.0.1 and later 3 releases. The promise covers:

- the public API: `sagaz.__all__`, `sagaz.choreography.__all__` and the behaviour the
  reference pages document;
- the storage format: the saga log's tables and Redis keys (ADR-041) and the envelopes on
  the wire, with their control-event schemas.

The kernel is additive, so it fits a minor release. The phases:

| Phase | Work | Risk |
|---|---|---|
| 0 | This ADR. `scripts/check_side_effects.py` as a CI ratchet: the library's counts may only go down | Low |
| 1 | Pure helpers move under `sagaz/kernel/`: compensation levels sorted by declaration, level computation, backoff, lateness judgement with `now`, retry classification. Old modules re-export them. The hash-seed fix lands here, as a bug fix | Low. The level order becomes stable, which is a visible change inside a level |
| 2 | The orchestration kernel: sections 3, 5 and 6. `Saga.run()` becomes the asyncio shell. The old engine and the shell run the whole test suite side by side, and their saga-log rows are compared through `canonical_value`, ids and times excepted | High. See below |
| 3 | The choreography participant kernel: section 4. `ChoreographyEngine` becomes its asyncio shell | High: the engine is about 11,000 lines |
| 4 | The embedding shell and the shared conformance corpus. A SOSE spike outside this repository runs one ADR-0024 flow | Medium |
| 5 | The old engine paths are removed | Low, once phases 2 and 3 are green |

The risks of phases 2 and 3:

- **Corner cases drift.** Timeouts become stale completions instead of cancelled
  coroutines. A step that catches `CancelledError` and finishes anyway is a completion
  today; in the kernel it arrives after `CancelStep` and is stale. The side-by-side run
  must cover it.
- **Hooks that mutate the context.** `on_enter` and similar hooks receive the live
  context and may change it in place. As commands, they run on a copy, and the shell
  returns the copy's difference (section 10, answer 7). Parallel steps that communicate
  through the shared dict while they run lose that channel. It was never documented.
- **Fewer writes.** One `WriteLog` per transition replaces several writes per step. The
  rows are the same. Listeners and metrics that count writes see fewer of them.
- **Tenant caps fixed at start.** `capped_timeout` and `capped_retries` read the
  tenant's quota from a context variable (ADR-020). The shell resolves them into the plan
  at `Start`. A resumed saga keeps the caps it started with, where today it reads the
  current ones.
- **Size gates.** Modules of at most 400 lines and complexity of at most 10 apply to the
  kernel as to the rest.

### 10. Answers to the design questions

The maintainer chose these answers on 2027-01-01. Each one lists the options rejected
and why.

1. **Cancellation is advisory.** `CancelStep` asks the host to stop a step. The only
   guarantee is the stale-completion rule: a completion that arrives after `CancelStep`
   is recorded and not carried on. A step's effect may still happen after the kernel
   cancelled it; the compensation handles it, as sagas already assume. The asyncio shell
   keeps cancelling the coroutine, as an optimization the kernel does not depend on.
   *Rejected:* making the host confirm a cancellation with `StepCancelled` before the
   kernel goes on, because a host that cannot cancel would block the saga. *Rejected:*
   letting each shell declare whether it can cancel, because it would split the semantics
   and make the conformance test depend on the shell.
2. **The kernel owns the step chart's transition table.** It writes the same
   configuration values ADR-040 stores today, so the storage format does not change.
   python-statemachine stays for validation and diagrams. A test generates the chart from
   the kernel's table and compares it with the current chart, so the two cannot drift
   apart. *Rejected:* the kernel calling python-statemachine synchronously, because the
   kernel's purity would then depend on an external library's internal state.
   *Rejected:* leaving the charts in the shell, because the embedding replay would then
   not cover them.
3. **The kernel's state is a fold of the log.** Every field follows from log events:
   timers (see 4), the grace window and the id counter of section 5 are recorded as
   events where no existing row carries them. These are new event types in the existing
   format; readers that do not know them skip them. *Rejected:* a snapshot of the kernel
   state in a reserved key, because it is a second source that must agree with the log.
   *Rejected:* deriving the missing fields from deadlines and start times, because a later
   change of a rule would change the past and break byte-for-byte replay.
4. **Timers are log events.** `ScheduleTimer` and `CancelTimer` are recorded in the
   transition's `WriteLog`, and each `TimerFired` the kernel consumes is recorded too, so
   a replay from the log sees the timer and the step's completion in the order the
   original run saw them (assertion 3 of section 6). The cost is one write per timer that
   fires. *Rejected:* deriving a firing from the deadline and the next event, because it
   is ambiguous exactly when a timeout races a completion at the same instant.
5. **Triggers and tenant quotas stay in the asyncio shell.** An embedding host schedules
   its own `Start` events and applies its own limits. They may become kernel ports later,
   if a second host needs them. *Rejected:* making them kernel ports now, because it adds
   scope that no host needs (SOSE does not).
6. **A nested saga is a step.** The parent emits `RunStep(child)`. The shell runs the
   child as a saga of its own, with its own log as today, and returns `StepSucceeded` or
   `StepFailed`. The conformance test applies to each saga on its own; replaying a parent
   with its children needs the children's logs too. *Rejected:* driving the child inline
   in the parent's state, because the child could no longer be resumed or observed as a
   saga of its own, and the storage format would change.
7. **Hooks run on a copy.** A hook receives a copy of the context. The shell returns the
   copy's difference in the hook's outcome event, and the kernel applies it in the next
   transition. Existing hooks keep working, and their effect becomes recorded and
   replayable. A return-value API (`return {"key": value}`) is added as the preferred
   form, and changing the context in place is deprecated with a `DeprecationWarning`, for
   removal in 4.0. Parallel steps that communicated through the shared dict while they run
   lose that channel. It was never documented, and the changelog will list it as a
   behaviour change. *Rejected:* keeping in-place changes only in the asyncio shell,
   because hooks would then sit outside replay and conformance.

## Consequences

### Positive

- SOSE, and any host with logical time and its own transaction, can run Sagaz's
  orchestration and choreography without a fork. The vocabulary SOSE's audit singled out
  (compensate, tombstones, deadlines, pivots, compensation order) becomes a library
  function.
- Sagaz can test itself by deterministic simulation: seeded schedules, faults and clock
  jumps, with no sleeps in the tests.
- The saga log becomes a replayable input journal. ADR-024's replay can rest on it.
- The hash-seed order and the completion-order merge become visible and fixed.
- Both engines share one decision core, so orchestration and choreography stop drifting
  apart on retries, deadlines and recovery.

### Negative

- Phases 2 and 3 rewrite the heart of the library: about 5,000 lines in
  `core/decorators` and 11,000 in `choreography`, behind an unchanged API.
- The plan must capture as data everything a decision reads. Any configuration that is
  an arbitrary callable, such as a retry predicate, has to be evaluated by the shell and
  passed in an event.
- The asyncio shell is still nondeterministic in the order of completions. The kernel
  makes runs replayable, not predictable.
- Two shells double the integration surface. The conformance corpus becomes a test suite
  to keep up with every feature.

## Alternatives Considered

**A. Inject a `Clock` and an `IdGenerator` into the current code, without a kernel.**
Three components already take a clock, so the pattern is known. The change is mechanical
across about 260 sites and keeps every structure. It removes one of SOSE's four
obstacles. The engine stays async, sleeps stay real unless the clock also sleeps, the
order stays the scheduler's, and the storage stays Sagaz's. A clock that sleeps is a
virtual-time event loop, which is alternative B. *Kept as a tactic*: the shell-side
library can take a clock this way for its own tests. It does not replace the kernel.

**B. A deterministic event loop.** A custom asyncio loop with virtual time and a seeded
ready queue would run the current engine unchanged, in the style of trio's `MockClock`.
Every real I/O driver (asyncpg, redis, aiokafka) breaks it unless faked. The order of the
ready queue is a CPython implementation detail. A synchronous host such as SOSE would
have to run a loop inside each tick. The storage would still sit outside the host's
transaction. *Rejected* as the integration path. It stays possible as a testing tool.

**C. Do nothing; SOSE builds its own, or wraps Sagaz.** SOSE's ADR-0024 draft already
plans its own compensable steps on `ScheduledWork`, with Sagaz as a reference. This
costs Sagaz nothing. The two implementations of pivots, lateness and compensation order
would then diverge. Wrapping Sagaz does not solve any of the four obstacles. *Rejected*
for Sagaz, though it stays SOSE's fallback if this ADR is declined.

**D. Replay-based durable execution, as in Temporal.** The user's saga code would be
written as a deterministic workflow and replayed from history. This imposes determinism
on user code and is a new programming model, not a 3.x change. *Rejected.*

## Open questions

None. The design questions raised with this proposal are answered in section 10 of
Decision.

## References

- [#1110](https://github.com/brunolnetto/sagaz/issues/1110): this proposal.
- SOSE [#1052](https://github.com/brunolnetto/sose/issues/1052) (the ADR-0024 draft) and
  [ADR-0022](https://github.com/brunolnetto/sose/blob/main/docs/architecture/decisions/adr-0022-persistence-core-and-capability-protocols.md)
  (its persistence port).
- [ADR-020](adr-020-multi-tenancy.md), [ADR-023](adr-023-pivot-irreversible-steps.md),
  [ADR-024](adr-024-saga-replay.md), [ADR-025](adr-025-event-driven-triggers.md),
  [ADR-029](adr-029-saga-choreography.md), [ADR-040](adr-040-statechart-saga-lifecycle.md),
  [ADR-041](adr-041-unified-saga-log.md),
  [ADR-044](adr-044-choreography-blueprint-and-role-scripts.md),
  [ADR-045](adr-045-choreography-forward-recovery.md).
- [Time axes](../../reference/time-axes.md) and
  [Forward recovery](../../reference/forward-recovery.md).
- Gary Bernhardt, "Boundaries", SCNA 2012, and "Functional Core, Imperative Shell",
  Destroy All Software, 2012.
- Alistair Cockburn, "Hexagonal Architecture", 2005.
- "Writing I/O-Free (Sans-I/O) Protocol Implementations",
  <https://sans-io.readthedocs.io/>.
- Evan Czaplicki, "The Elm Architecture", <https://guide.elm-lang.org/architecture/>.
- Jérémie Chassaing, "Functional Event Sourcing Decider", 2021,
  <https://thinkbeforecoding.com/post/2021/12/17/functional-event-sourcing-decider>.
- Will Wilson, "Testing Distributed Systems w/ Deterministic Simulation", Strange Loop
  2014.
- Jingyu Zhou et al., "FoundationDB: A Distributed Unbundled Transactional Key Value
  Store", SIGMOD 2021.
- Tyler Akidau et al., "The Dataflow Model", VLDB 2015.
- Hector Garcia-Molina and Kenneth Salem, "Sagas", SIGMOD 1987.
- Temporal documentation, workflow determinism, <https://docs.temporal.io/workflows>.
