# Saga State Machine

Mermaid diagrams of an orchestrated saga's statuses (`SagaStatus`) and its steps'
statuses (`SagaStepStatus`), both defined in `sagaz/core/types/_enums.py`. The normative
table of statuses, the events that record each transition and the choreographed
equivalent are in the [saga lifecycle](../../reference/saga-lifecycle.md) reference.

## Saga Execution Flow

```mermaid
stateDiagram-v2
    [*] --> PENDING: saga created

    PENDING --> EXECUTING: run() starts

    EXECUTING --> COMPLETED: every step succeeded
    EXECUTING --> COMPENSATING: a step failed, completed steps to undo
    EXECUTING --> ROLLED_BACK: a step failed, nothing completed to undo
    EXECUTING --> FORWARD_RECOVERY: a step failed after a pivot, recovery stopped

    COMPENSATING --> ROLLED_BACK: every compensation succeeded, no completed pivot
    COMPENSATING --> PARTIALLY_COMMITTED: every compensation succeeded, a completed pivot stays
    COMPENSATING --> FAILED: a compensation failed

    FORWARD_RECOVERY --> EXECUTING: resumed by a person (SagaResumed)
    FORWARD_RECOVERY --> COMPLETED: resolved (SagaResolved)
    FORWARD_RECOVERY --> PARTIALLY_COMMITTED: resolved (SagaResolved)

    COMPLETED --> [*]
    ROLLED_BACK --> [*]
    PARTIALLY_COMMITTED --> [*]
    FAILED --> [*]
```

- `COMPLETED`, `ROLLED_BACK`, `PARTIALLY_COMMITTED` and `FAILED` are ended: the saga does
  not leave them. `FORWARD_RECOVERY` is open: nothing runs, and the saga waits for a person
  to resume or resolve it.
- When several outcomes apply, the order is `FORWARD_RECOVERY`, then `FAILED`, then
  `PARTIALLY_COMMITTED`, then `ROLLED_BACK`. A recovery handler that answers
  `COMPENSATE_PIVOT` undoes the pivot too, so the saga ends `ROLLED_BACK`.
- The engine's state chart (`SagaStateMachine` in `sagaz/core/execution/state_machine.py`)
  has six states: pending, executing, compensating, completed, rolled back and failed. The
  two pivot outcomes are the status a failed run reports, decided from the completed pivots
  and the recovery answer; a stop for forward recovery leaves the chart through its
  `fail_unrecoverable` transition. The recorded events never pass through `COMPENSATING`
  on the way to `FORWARD_RECOVERY`.

## Step Execution States

```mermaid
stateDiagram-v2
    [*] --> PENDING

    PENDING --> EXECUTING: start
    EXECUTING --> EXECUTING: retry (attempts left)

    EXECUTING --> COMPLETED: success
    EXECUTING --> FAILED: error or timeout, retries exhausted

    COMPLETED --> COMPENSATING: the saga compensates
    COMPENSATING --> COMPENSATED: compensation succeeded
    COMPENSATING --> FAILED: compensation failed

    COMPLETED --> TAINTED: a pivot that depends on it completed
    PENDING --> SKIPPED: skipped by a person resuming forward
    FAILED --> SKIPPED: skipped by a person resuming forward

    COMPLETED --> [*]
    COMPENSATED --> [*]
    FAILED --> [*]
    TAINTED --> [*]
    SKIPPED --> [*]
```

A timeout is a failed attempt: a step is retried within `EXECUTING` until its attempts run
out. A `TAINTED` step completed before a pivot that depends on it, so it is not
compensated. A `SKIPPED` step is one a person skipped when resuming a saga stopped for
forward recovery: it does not run, has no result and is not compensated. In
`SagaStepStateMachine` a failed compensation ends in `failed`; the step chart names that
state `compensation_failed`. With `use_step_statechart=True` each step is a region of the saga's chart and
its state is recorded on the [saga log](../../reference/saga-log.md); see [Step charts](../../library/orchestration/step-statechart.md).

## Compensation Flow

```mermaid
flowchart TD
    subgraph Saga["Saga: order-processing"]
        A[Step 1: Reserve Inventory] --> B[Step 2: Charge Payment]
        B --> C[Step 3: Ship Order]
    end

    C -->|FAILS| COMP[Start Compensation]

    subgraph Compensation["Compensation (reverse dependency order)"]
        COMP --> B2[Comp 2: Refund Payment]
        B2 --> A2[Comp 1: Release Inventory]
    end

    A2 --> DONE[ROLLED_BACK]
```

The failed step itself is not compensated: it did not complete. Steps that do not depend on
one another are compensated in parallel. If `Charge Payment` were a pivot, it and
`Reserve Inventory` would stay done and the saga would end `PARTIALLY_COMMITTED`.

## Parallel Step Execution

```mermaid
flowchart LR
    START([Start]) --> P1[Step 1]
    START --> P2[Step 2]
    START --> P3[Step 3]

    P1 --> JOIN{All Complete?}
    P2 --> JOIN
    P3 --> JOIN

    JOIN -->|Yes| NEXT[Continue]
    JOIN -->|One failed| STRAT[Failure strategy:<br/>fail fast, wait for all,<br/>or fail fast with grace]
    STRAT --> COMP[Compensate the completed steps]
```

## Status Enum Reference

| Status | Description |
|--------|-------------|
| `PENDING` | Saga created, not yet started |
| `EXECUTING` | Steps are executing |
| `COMPLETED` | All steps succeeded |
| `COMPENSATING` | A step failed; completed steps are being undone |
| `ROLLED_BACK` | A step failed and every completed step was undone |
| `PARTIALLY_COMMITTED` | A step failed after a pivot completed; what could be undone was, the pivot and its ancestors stay done |
| `FORWARD_RECOVERY` | A step failed after a pivot and its forward recovery stopped; nothing was undone, and the saga waits for a person |
| `FAILED` | A compensation failed too: some effects remain that should not |
