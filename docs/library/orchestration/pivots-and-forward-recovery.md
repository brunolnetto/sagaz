# Pivots and forward recovery

A **pivot** is a step that cannot be undone: before it, a failed saga rolls back; after
it, the saga can only move forward. What a pivot is, and the rules below, are explained in
[Pivots](../../concepts/pivots.md).

## A pivot

```python
from sagaz import Saga, action, compensate

class OrderSaga(Saga):
    saga_name = "order"

    @action("reserve")
    async def reserve(self, ctx): ...

    @compensate("reserve")
    async def release(self, ctx): ...

    @action("charge", depends_on=["reserve"], pivot=True)     # the point of no return
    async def charge(self, ctx): ...

    @action("ship", depends_on=["charge"])
    async def ship(self, ctx): ...
```

Once `charge` completes, neither it nor `reserve`, the step it depends on, is compensated
(see [How Sagaz applies it](../../concepts/pivots.md#how-sagaz-applies-it)).

## When a step fails after the pivot

By default the saga undoes what is still reversible (the steps that completed *after* the
pivot and have a compensation), keeps the pivot and its ancestors, and raises
`SagaFailedError` with the status **`PARTIALLY_COMMITTED`**:

```python
from sagaz import SagaFailedError, SagaStatus

try:
    await OrderSaga().run(order)
except SagaFailedError as failure:
    if failure.status == SagaStatus.PARTIALLY_COMMITTED:
        ...   # the customer was charged and the order did not ship: someone must act
```

| `failure.status` | What happened |
|---|---|
| `ROLLED_BACK` | Everything that completed was undone |
| `PARTIALLY_COMMITTED` | A pivot completed. What could be undone was; the pivot and its ancestors stay done |
| `FORWARD_RECOVERY` | The saga stopped after a pivot without undoing anything, and waits for a person |
| `FAILED` | A compensation failed too |

Before 2.6.0, a saga that failed after a pivot reported `ROLLED_BACK`.

## Recovering forward

Give the step a handler that decides what to do instead of rolling back. It gets the saga
context and the step's error, and returns a `RecoveryAction`:

```python
from sagaz import RecoveryAction, forward_recovery

class OrderSaga(Saga):
    ...

    @forward_recovery("ship", max_retries=3)
    async def recover_shipping(self, ctx, error):
        if isinstance(error, CarrierUnavailable):
            ctx["carrier"] = "backup"                   # the retried step reads it
            return RecoveryAction.RETRY_WITH_ALTERNATE
        await open_support_ticket(ctx["order_id"], error)
        return RecoveryAction.MANUAL_INTERVENTION
```

| The handler returns | The saga |
|---|---|
| `RETRY`, `RETRY_WITH_ALTERNATE` | Runs the step again, with its own retries and timeout. At most `max_retries` times (default 3) |
| `SKIP` | Leaves the step failed, with no result and no compensation, and goes on. The steps that depend on it run: put in the context what they need |
| `MANUAL_INTERVENTION` | Stops. Nothing is compensated, and the status is `FORWARD_RECOVERY` |
| `COMPENSATE_PIVOT` | Rolls everything back, the pivot and its ancestors included. The status is `ROLLED_BACK`. Use it only if the pivot can be undone after all (a refund) |

- **After a pivot, unless asked for:** the handler is asked when its step is downstream of
  a pivot that completed. A step that fails before the pivot, or in a branch that does not
  follow it, rolls back as usual, unless the handler is declared `before_pivot=True`
  ([below](#waiting-for-a-person-before-a-pivot)).
- **When recovery cannot go on:** retries that run out, a handler that raises, one that
  takes longer than its `timeout_seconds` (default 30), and an answer that is not a
  `RecoveryAction` all stop the saga in `FORWARD_RECOVERY`. sagaz does not undo a saga whose
  handler was written to move it forward.
- **A stopped saga:** the saga log records it with the status `forward_recovery`, and
  `failure.failed_step` names the step. Nothing continues it on its own: a person resumes
  it or resolves it, below. `sagaz saga list --status forward_recovery --saga-log-url URL`
  lists the sagas that wait.

## Resuming or resolving a stopped saga

Once the cause is fixed, a person decides, through the saga (#717, #835):

```python
saga = OrderSaga(config=config)  # the same class and saga log as the run

await saga.pending_steps("order-42")   # ["ship", "notify"]: what a resume runs
await saga.resume_forward(             # the same run and saga id: SagaResumed
    "order-42",
    context={"carrier": "backup"},     # read by the steps, as after RETRY_WITH_ALTERNATE
    resumed_by="alice",
    note="the truck broke down",
)
await saga.resolve(                    # nothing runs: SagaResolved
    "order-43", resolution="completed", resolved_by="bob", note="shipped by hand"
)
```

- **`resume_forward`** runs the step it stopped at again, through its handler with a full
  `max_retries` if it fails again, then the steps after it. The completed steps stay done.
  `skip=["ship"]` passes over pending steps after a completed pivot, as a handler's `SKIP`
  does. It returns the context, or raises `SagaFailedError` if the run fails or stops again.
- **`resolve`** ends the saga `completed` (the work was done outside sagaz, or by a
  [replay](../state/saga-replay.md): `replayed_as=` its saga id) or `partially_committed` (it is
  left undone; nothing is compensated).
- **One decision wins.** A saga that is not in `forward_recovery`, or that another person
  already resumed or resolved, is refused with `NotAwaitingRecoveryError`, and nothing of
  that request runs. A `partially_committed` saga is ended: replay it instead.
- **The tenant:** the ambient one, or `tenant=`.
- **A run whose process died** is left `executing` or `compensating`, not
  `forward_recovery`: a [`RecoveryWorker`](step-statechart.md#recovery-worker) finishes it,
  and leaves the stopped sagas to a person.

The same from the command line:

```bash
sagaz saga pending order-42 --saga shop.sagas:OrderSaga
sagaz saga resume order-42 --saga shop.sagas:OrderSaga --context '{"carrier": "backup"}' --by alice
sagaz saga resolve order-43 --resolution completed --by bob --saga-log-url postgresql://app@db/orders
```

`pending`, `resume` and `compensate` load the saga from `--saga`, whose configuration
gives the saga log; `resolve` runs no step, so `--saga-log-url` (or `SAGAZ_SAGA_LOG_URL`)
is enough. The [saga lifecycle](../../reference/saga-lifecycle.md#forward-recovery-resume-and-resolve)
reference defines what each records on the log.

## Waiting for a person before a pivot

Sometimes a step fails on an input a person can fix, such as a wrong postal code, and
undoing everything to start again is worse than waiting. `before_pivot=True` lets the
handler stop such a saga before any pivot completed (#974):

```python
class OrderSaga(Saga):
    @action("validate_address", depends_on=["reserve"])
    async def validate_address(self, ctx): ...

    @forward_recovery("validate_address", before_pivot=True, max_wait=3600)
    async def ask_a_person(self, ctx, error):
        await open_support_ticket(ctx["order_id"], error)
        return RecoveryAction.MANUAL_INTERVENTION
```

The saga stops in `forward_recovery`, with its reservations in place. A person then:

- **resumes it** with the corrected values: `resume_forward("order-42", context={"postal_code": "01310-100"})`;
- **resolves it**, as after a pivot;
- **or has it compensated**: `compensate_stopped("order-42", ordered_by="alice", note="customer left")`,
  or `sagaz saga compensate order-42 --saga shop.sagas:OrderSaga --by alice`. The completed
  steps are undone as when a run fails, and the saga ends `rolled_back`.

Before a pivot the handler may answer `RETRY`, `RETRY_WITH_ALTERNATE` or
`MANUAL_INTERVENTION`; `SKIP` and `COMPENSATE_PIVOT` stop the saga instead, and
`resume_forward(skip=)` refuses the stopped step. `sagaz saga list` marks such sagas
`UNDOABLE`. With `max_wait`, a [`RecoveryWorker`](step-statechart.md#recovery-worker)
compensates a saga that waited longer than that many seconds; without it, the saga waits
until a person decides.

## Without a class

`add_step()` takes the same two things: `pivot=True`, and the recovery handler as
`forward_recovery=`, a function of the context and the error.

```python
from sagaz import RecoveryAction, Saga

async def recover_shipping(ctx, error):
    ctx["carrier"] = "backup"
    return RecoveryAction.RETRY_WITH_ALTERNATE

saga = Saga(name="order")
saga.add_step("reserve", reserve, release)
saga.add_step("charge", charge, depends_on=["reserve"], pivot=True)
saga.add_step("ship", ship, depends_on=["charge"], forward_recovery=recover_shipping)
```

A plain function is retried at most 3 times and may take 30 seconds. To change that,
decorate it: `@forward_recovery("ship", max_retries=5, timeout_seconds=10)`.

## Several pivots

A saga may have more than one pivot: a step stays done if it is a completed pivot or a
step a completed pivot depends on, and everything else that ran is undone. What that means
for pivots in series and in parallel is in
[Several pivots](../../concepts/pivots.md#several-pivots).

**Pivots in parallel branches** make the outcome depend on the order they complete in
(see [the limitations of pivots](../../concepts/pivots.md#limitations)). sagaz warns when
it sees such a saga:

```text
ParallelPivotsWarning: saga 'payment': the pivots 'charge_card' and 'reserve_account' are in
parallel branches. If one branch fails, which of them stays done depends on the order
they complete in. Chain them with depends_on if they must commit together.
```

If the two must commit together, make one depend on the other. If the branches are
independent on purpose (two devices updated side by side), silence it:

```python
import warnings
from sagaz import ParallelPivotsWarning

warnings.filterwarnings("ignore", category=ParallelPivotsWarning)
```

## In a choreography

A handler can be a pivot too: `@on_event("stock.reserved", pivot=True)`. Once it
completes, every participant keeps what it had done in the transaction, and a
transaction compensated after it ends `partially_committed`, as here. See
[Pivots in a choreography](../choreography/pivots.md#mark-a-pivot). A handler that fails after a pivot
can recover forward with `@forward_recovery(event_type)`: see
[Forward recovery after a pivot](../choreography/pivots.md#recover-forward-after-a-pivot). A
participant that stops moves its transaction to `forward_recovery` too, its deadline is
suspended, and a person resumes or resolves it with `ChoreographyEngine.resume()` and
`resolve()` or `sagaz choreography resume` and `resolve`: see
[Answering a stop](../choreography/pivots.md#answer-a-stop).

## What the statuses mean elsewhere

- **The saga log's status**, `SagaFailedError.status`, listeners (`on_saga_failed`) and
  `SagaOrchestrator.get_statistics()` report the four statuses above.
- **The saga log** records the two statuses with events of their own: `SagaPartiallyCommitted` ends a partially committed saga, and
  `SagaStoppedForRecovery` leaves one waiting in `forward_recovery`. The
  [saga lifecycle reference](../../reference/saga-lifecycle.md) defines the events, the
  transitions and how reports count both statuses.
