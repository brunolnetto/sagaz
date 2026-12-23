# A saga as a node

A saga can do the work of a larger whole: a step of another saga, or a participant of a
choreography whose service owns the local work with an orchestrated saga. This page is
the contract between the saga (the **node**) and what surrounds it (the **parent**),
from #677.

## The idea

Composition is natural for choreographies of orchestrations: a participant is a black
box, and inside its service an orchestrated saga can own the local work. The parent
then needs four things from the node, one per way it went wrong before 2.12.0:

1. **A definite outcome.** An exception meant "undo me" whether the node had undone
   itself, stopped after its point of no return, waited for a person or failed to
   compensate.
2. **A category derived from inside, per run.** A node whose pivot step completed in
   this run is a point of no return for its parent; one that failed before its pivot is
   undone whole. Declaring `pivot=` on the parent's step could not say which.
3. **Undoing after it completed**, while the whole has not ended: a node's completion
   is provisional until its parent's.
4. **A stable identity**, so that a node run again (a redelivered event, a retried
   step) resumes instead of running twice.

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

- **The category, per run.** The node is a point of no return when one of its pivot
  steps completed in the run: the parent taints the step's ancestors, as a pivot step
  does, and a choreography publishes `choreography.pivoted` when the pivot step
  completes, not when the handler returns. `saga=` with `pivot=` is refused: it is
  computed. One `choreography.pivoted` is enough, at the first pivot: a second one inside
  changes nothing outside.
- **Undoing a completed node.** When the parent compensates after the node completed,
  the node's compensation is `Saga.compensate_completed(saga_id)`: from its stored run,
  `completed` → `compensating` → `rolled_back`, or `partially_committed` when a pivot
  stays (the pivot and its ancestors stay done; the steps after it are undone), or
  `failed`. It is the same rule as a failed run's: *a step stays if it is a completed
  pivot or an ancestor of one; everything else that ran is undone.*
- **Identity.** A child saga's id is the parent's id and the step's name
  (`<parent>/<step>`), or the participant's name and the event's id. Run again with that
  id, the stored run is read: ended, its outcome is used; left `executing` by a process
  that died, it continues where it stopped (`continue_interrupted`), once its run lease
  is free, so a run still alive elsewhere is not doubled.
- **Retention.** A node's state is kept in `SagaConfig.storage` (or the unified log) as
  every saga's is, so it can be undone or read back until the whole ended.
- **Retries.** A node step or handler is not retried unless asked (`max_retries=`): run
  again, the node answers what it did.

## Limitations

- **The node's storage.** Undoing a completed node and reading back a node run again
  need its state: the default in-memory storage keeps it for the process; across
  restarts give the child a durable `SagaConfig.storage` or the unified log.
- **A late compensation may need to know it is late.** Voiding an authorization right
  after the step differs from refunding hours later; `compensate_completed` passes a
  `reason`, and listeners get it with `on_saga_failed`, but the compensation itself is
  the step's own.
- **A parent resumed after a stop** reads a nested step's child from storage; whether
  its pivot completed is taken from the stored run.
- **An orchestration of choreographies** is out of scope and discouraged: a
  choreography's outcome exists only through its tracker, a step's timeout cancels
  nothing, and a completed choreography cannot be undone (its participants forget a
  transaction's actions on its completion event).
- **A choreography of choreographies** needs no nesting: sharing the correlation id and
  the lineage, it is one larger choreography. Its organisation (subgraphs, acyclicity,
  joins) is the map's ([#627]).

## Literature

- H. Garcia-Molina and K. Salem, *Sagas* (1987): nested sagas and their compensation.
- J. Gray and A. Reuter, *Transaction Processing: Concepts and Techniques* (1992):
  nested and multi-level transactions, where a subtransaction's commit is provisional
  until its parent's.

[#627]: https://github.com/brunolnetto/sagaz/issues/627
