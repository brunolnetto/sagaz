# A saga as a node

A saga can do the work of a larger whole. It can be a step of another saga, or a
participant of a choreography whose service runs the local work as an orchestrated saga.
This page is the contract between the saga, the **node**, and what surrounds it, the
**parent**.

## The idea

Composition comes naturally to a choreography of orchestrations. A participant is a black
box, and inside its service an orchestrated saga can own the local work. The parent then
needs four things from the node:

1. **A definite outcome.** An exception alone cannot tell the parent what happened. The
   node may have undone itself, stopped after its point of no return, waited for a person
   or failed to compensate.
2. **A category derived from inside, per run.** A node whose pivot step completed in this
   run is a point of no return for its parent. A node that failed before its pivot is
   undone whole. A fixed `pivot=` on the parent's step cannot say which.
3. **Undoing after it completed.** A node's completion is provisional until its parent's,
   so the parent may still undo it.
4. **A stable identity.** A node run again, after a redelivered event or a retried step,
   resumes instead of running twice.

## How Sagaz applies it

```python
from sagaz import Saga, action, compensate
from sagaz.choreography import ChoreographedSaga

class OrderSaga(Saga):
    @action("reserve")
    async def reserve(self, ctx): ...

    @action("pay", depends_on=["reserve"], saga=PaymentSaga)
    async def pay(self, ctx):
        return {"amount": ctx["total"]}  # the child's context (None: the parent's)

payments = ChoreographedSaga(name="payments").on(
    "stock.reserved", saga=PaymentSaga, emits={"payment.captured"}
)
```

One outcome table serves both entry points:

| The node's saga | Its parent saga | Its choreography |
|---|---|---|
| `completed` | goes on; the child's context is the step's result, under its name | emits its result (the one type in `emits`, with the child's context) |
| `rolled_back` | compensates, as for a failed step | asks for compensation |
| `partially_committed` | compensates, keeping the step's ancestors: it ends `partially_committed` | asks for compensation; its pivot was announced, so its ancestors stay and the transaction ends `partially_committed` |
| `forward_recovery` | stops for a person (`forward_recovery`), without compensating | stops (`choreography.stopped`): the transaction waits, nothing is compensated |
| `failed` | compensates, and ends `failed` | asks for compensation and reports its own compensation failed: the transaction ends `failed` |

### The category, per run

The node is a point of no return when one of its pivot steps completed in the run:

- The parent taints the step's ancestors, as it does for a pivot step.
- A choreography publishes `choreography.pivoted` when the node's pivot step completes,
  not when the handler returns. One notice, at the first pivot, is enough: a second one
  inside the node changes nothing outside.

Sagaz computes the category, so `saga=` together with `pivot=` is refused.

### Undoing a completed node

The parent may compensate after the node completed. The node's compensation is then
`Saga.compensate_completed(saga_id)`, which runs from the node's stored run. The node
goes from `completed` to `compensating`, and ends in one of three states:

- `rolled_back`;
- `partially_committed`, when a pivot stays: the pivot and its ancestors stay done, and
  the steps after it are undone;
- `failed`, when a compensation fails.

It is the same rule as a failed run's: *a step stays if it is a completed pivot or an
ancestor of one; everything else that ran is undone.*

### Identity

A child saga's id is the parent's id and the step's name (`<parent>/<step>`). In a
choreography, it is the participant's name and the event's id. When the node runs again
with that id, Sagaz reads the stored run:

- If the run ended, its outcome is used.
- If a process died and left it `executing`, it continues where it stopped
  (`continue_interrupted`). It waits until its run lease is free, so a run still alive
  elsewhere is not doubled.

### Retention and retries

- A node's state is kept on the saga log, as every saga's is. So it can be undone or read
  back until the whole ends.
- A node step or handler is not retried unless you ask (`max_retries=`). Run again, the
  node answers what it did.

## Limitations

- **The node's saga log.** Undoing a completed node, and reading back a node run again,
  both need its state. The default in-memory saga log keeps it only for the process. To
  survive restarts, give the child a durable saga log.
- **A late compensation may need to know it is late.** Voiding an authorization right
  after the step differs from refunding hours later. `compensate_completed` passes a
  `reason`, and listeners get it with `on_saga_failed`. The compensation itself is still
  the step's own.
- **A parent resumed after a stop** reads a nested step's child from the saga log. It
  takes whether the child's pivot completed from the stored run.
- **An orchestration of choreographies** is out of scope and discouraged:
  - a choreography's outcome exists only through its tracker;
  - a step's timeout cancels nothing;
  - a completed choreography cannot be undone, because its participants forget a
    transaction's actions on its completion event.
- **A choreography of choreographies** needs no nesting. Sharing the correlation id and
  the lineage, it is one larger choreography. Its organisation into subgraphs, acyclicity
  and joins is the map's: see [Map a choreography across services](../library/choreography/status.md#map-a-choreography-across-services).

## Literature

- H. Garcia-Molina and K. Salem, *Sagas* (1987): nested sagas and their compensation.
- J. Gray and A. Reuter, *Transaction Processing: Concepts and Techniques* (1992):
  nested and multi-level transactions, where a subtransaction's commit is provisional
  until its parent's.
