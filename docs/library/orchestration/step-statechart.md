# Step charts: where every step is, and resuming compensation

This guide shows how to see where every step of a saga is, and how to finish a
compensation that a dead process left half done.

By default a saga's state machine tracks the saga only: `executing`, `compensating`,
`rolled_back` and so on. With a **step chart**, each step has a region of its own in the
state machine. The saga's configuration, which it reports and records, then says where
every step is. Another process can then finish an interrupted compensation.
[ADR-040](../../architecture/adr/adr-040-statechart-saga-lifecycle.md) explains the
design.

## Turn it on

```python
saga = Saga("order", use_step_statechart=True)
# or for every saga: configure(SagaConfig(..., use_step_statechart=True))
```

The flag changes only the configuration. Statuses, results, `current_state` and stored
statuses stay the same.

A declarative `Saga` takes the flag as an argument, as a class attribute or from
`SagaConfig`:

```python
class OrderSaga(Saga):
    saga_name = "order"
    use_step_statechart = True
```

## Read where each step is

While the saga runs, `saga.state_configuration` holds the lifecycle and each step's state:

```python
[
    "active", "lifecycle", "compensating", "steps",
    "step/reserve", "step/reserve/compensating",
    "step/charge",  "step/charge/compensated",
    "step/ship",    "step/ship/failed",
]
```

- **Step states:** `pending`, `executing`, `completed`, `failed`, `compensating`,
  `compensated`, `compensation_failed` and `tainted`.
- **Pivots** (`@action(..., pivot=True)`, or its alias `@step`, in declarative sagas):
  - once a pivot completes, the completed steps it depends on become `tainted`;
  - the chart refuses to compensate a tainted step or a completed pivot;
  - when forward recovery answers `COMPENSATE_PIVOT`, they are compensated too, with the
    `compensate_pivot` event, and the saga ends `ROLLED_BACK`.
- **Step names:** they are percent-encoded, so `a/b` becomes `step/a%2Fb`.
- **After the saga ends:** the configuration is flat again (`["rolled_back"]`).

```python
from sagaz.core.execution.step_statechart import step_states, lifecycle_state

step_states(["reserve", "charge", "ship"], configuration)
# {"reserve": "compensating", "charge": "compensated", "ship": "failed"}
```

Snapshots (`ReplayConfig(enable_snapshots=True, ...)`) store the configuration. With
the flag on and the `AFTER_EACH_STEP` strategy, a snapshot is also taken after each
step's compensation. It is the checkpoint to resume from.

## Resume a compensation {#resuming-a-compensation}

A saga records its configuration on its [saga log](../state/unified-saga-log.md) at
these points:

- when a step starts, before its action is called;
- when a step completes;
- after each compensated step.

If the process running the saga dies, another process can finish the compensation from
that record:

```python
saga = OrderSaga(config=config)                      # the same step definitions

await saga.pending_compensations(saga_id)   # ["reserve"]: charge was already compensated
saga.in_doubt_steps()                       # steps that were executing: check them yourself
status = await saga.resume_compensation(saga_id)     # ROLLED_BACK, or FAILED
```

- **What is pending:** `pending_compensations` reads the stored state and compensates
  nothing. It lists the steps `resume_compensation` would undo, in its order.
- **Order:** it compensates in the compensation graph's order. Compensations that had
  succeeded are not run again, and no list of completed steps is needed.
- **Locked steps:** tainted and pivot steps are left as they are.
- **In-doubt steps:** a step that was **executing** when the run stopped is not
  compensated, because nobody knows whether its action took effect. It is logged and
  listed by `in_doubt_steps()`. A step whose compensation covers a start,
  `@compensate(when="started")`, is the exception: it is undone.
- **A start that cannot be recorded:** the step fails without running, so a step that
  ran is never recorded as `pending`. `SagaConfig.tolerate_persistence_errors` turns
  this off.
- **Cost:** with the step chart, a run records its state twice per step instead of once
  per level. On 10 sequential steps, that adds about 1 ms per step on SQLite and on a
  local PostgreSQL, and nothing measurable in memory.
- **Idempotency:** a step that was **compensating** has its compensation run again, so
  compensations should be idempotent.
- **Saga log:** the outcome is recorded on the saga log too.
- **Forward re-execution:** [saga replay](../state/saga-replay.md) resumes forward
  execution.

### Let a recovery worker do it {#recovery-worker}

A `RecoveryWorker` finds the sagas whose process died and finishes them, so nobody has
to call `resume_compensation()` by hand:

```python
from sagaz import RecoveryWorker

worker = RecoveryWorker([OrderSaga, RefundSaga], config=config, interval=30)
await worker.run()          # or: done = await worker.run_once()
```

- **Where it looks:** it lists each saga class's sagas from the saga log the class
  records on.
- **Who runs a saga:** each run holds a lease in `SagaConfig.storage`, renewed every
  third of `SagaConfig.run_lease` (60 s by default). The worker takes only a saga that is
  executing or compensating and whose lease has expired. So it never takes a slow saga
  that is still alive, and two workers never resume the same saga. When sagas run in
  more than one process, give the worker a storage with leases: SQLite, PostgreSQL or
  Redis.
- **What it does:** a forward run that `continue_resumed()` had started goes on.
  `resume_compensation()` compensates any other run. Each pass returns a
  `Recovered(saga_id, saga_name, outcome, detail)` for each saga it took.
- **What it leaves alone:**
  - sagas waiting for a person (`forward_recovery`);
  - saga classes not given to the worker;
  - every saga, when the storage has no leases (a custom storage without the slot
    operations).
- **Without the step chart:** a saga class without `use_step_statechart` is reported as
  `skipped`.
- **Idempotency:** the compensation that was running when the process died runs again.
