# Pivots and stops

This guide shows how to mark an action that cannot be undone, and how to recover
forward after it. It also shows how a person answers a participant that stopped.
[Pivots](../../concepts/pivots.md#in-a-choreography) explains the idea.

## Mark a pivot

Some actions cannot be undone, such as a captured payment or a parcel handed to a
carrier. Mark their handler as a **pivot**, a point of no return:

```python
class Payments(ChoreographedSaga):
    @on_event("stock.reserved", pivot=True)
    async def charge(self, event: Event) -> None:
        await capture(event.data["order_id"])
        await self.emit("payment.captured")

payments.on("stock.reserved", charge, pivot=True)      # without a subclass
```

Once a pivot handler completes, the participant publishes `choreography.pivoted`. Its
`lineage` names the actions that led to the pivot. A later `choreography.compensate`
keeps the pivot and those actions, and undoes everything else. The transaction then ends
`partially_committed`.

Take the order example, and say shipping fails after `charge`. The stock stays
reserved and the payment stays captured. A label printed after the payment is cancelled.
The transaction ends `partially_committed`, unless shipping
[recovers forward](#recover-forward-after-a-pivot).

## Make sure a pivot is kept

- **Leave the pivot time to finish.** The pivot notice must reach the other
  participants before a request to compensate. Give the transaction a deadline that
  leaves the pivot time to finish.
  [The limitations of pivots](../../concepts/pivots.md#limitations) explain why.
- **Keep the participant's name.** The lineage names participants by `name`, the key
  their state uses too. See [Who a participant is](services.md#keep-a-participants-name).
- **Carry the lineage in every service.** It travels in the
  [event envelope](../../reference/choreography-options.md#the-event-envelope). An event
  without a lineage hides the actions before it, and they are undone. Watch
  `sagaz_choreography_events_without_lineage_total`: it should stay at zero
  ([older producers](../../reference/choreography-options.md#compatibility)).
- **Give the participant a durable state.** A participant kept in memory forgets what
  led to the pivot after a restart. Another replica never knew it. The engine logs a
  warning when it starts a pivot participant with its state in memory.

## Recover forward after a pivot

A handler that fails after a pivot can recover forward instead of asking for
compensation. Declare a recovery handler for the event type, next to the handler:

```python
from sagaz import RecoveryAction
from sagaz.choreography import ChoreographedSaga, Event, forward_recovery, on_event


class Shipping(ChoreographedSaga):
    @on_event("payment.captured", emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        await book(event.data.get("carrier", "primary"))
        await self.emit("order.shipped")

    @forward_recovery("payment.captured", max_retries=3, timeout_seconds=30.0)
    async def ship_failed(self, event: Event, error: Exception):
        if isinstance(error, ConnectionError):
            return RecoveryAction.RETRY_WITH_ALTERNATE, {"carrier": "backup"}
        return RecoveryAction.MANUAL_INTERVENTION
```

Without a subclass, write `shipping.on("payment.captured", ship, recover=ship_failed)`.
The function then takes `(event, error, participant)`.

The engine asks the recovery handler once the handler's own retries run out. It asks
only when the failed event descends from a pivot whose notice the participant recorded.
Before a pivot, the failure compensates as usual. The participant carries out the
answer in the same delivery. [Recovery answers](../../reference/choreography-options.md#forward-recovery-answers)
lists what each answer does.

When the recovery handler asks for a person, or cannot answer, the participant
**stops**:

1. It records the stop in its state and compensates nothing.
2. It publishes `choreography.stopped`, with the error, the reason and the `stop_id`.
3. The tracker moves the transaction to `forward_recovery`, where it waits for a person.
   It stays there even if another branch completes it.
4. The participant that owns the transaction's [deadline](deadlines.md) suspends it.

`sagaz choreography list --status forward_recovery` lists the transactions that wait.

Keep in mind:

- **Recovery is local policy.** A `Role` does not declare it. What the recovery handler
  emits follows the failed handler's rules: its `emits=`, and its role when the engine
  has a `choreography=`. An undeclared type raises `ContractViolationError` in the
  recovery handler, which stops. A `SKIP` does not have to emit what the role expects.
- **The state must keep stops.** Every shipped state does. `register()` refuses a
  recovery handler on a state that does not, and the engine warns about one in memory.
- **The delivery's lease covers the recovery retries.** After a crash during them, the
  reservation expires and the redelivery starts again with a full budget. A redelivery
  of an event whose stop is open does not run the handler again.

## Answer a stop

`sagaz choreography status <id>` shows the open stops of a transaction, each with its
error and its id. You can answer in two ways:

```python
# Fix the cause, then run the stopped handler again, on the same event.
await engine.resume("order-1", stop_id, data_update={"carrier": "backup"},
                    resumed_by="ana", note="primary carrier down", wait=30)

# The work was done outside: do not run it, and emit what it would have emitted.
await engine.resume("order-1", stop_id, skip=True, emit=[("order.shipped", {})],
                    resumed_by="ana", wait=30)

# Or end the transaction, running nothing: "completed" or "partially_committed".
await engine.resolve("order-1", resolution="partially_committed", resolved_by="ana", wait=30)
```

The same from a shell, with the bus in the `SAGAZ_BUS_*` variables:

```bash
sagaz choreography resume order-1 <stop-id> --data '{"carrier": "backup"}' --by ana --bus redis
sagaz choreography resume order-1 <stop-id> --skip --emit order.shipped --by ana --bus redis
sagaz choreography resolve order-1 --resolution partially_committed --by ana --bus redis
```

How an answer works:

- **It is a request.** The participant that stopped decides, wherever it runs, so it
  must be up. With `wait=`, the call returns the participant's `choreography.resumed` or
  `choreography.resolved`. It raises `NotAwaitingRecoveryError` if the participant
  refused, because the stop was already answered or the transaction was compensated.
  It raises `TimeoutError` if no answer came. The request then stays on the bus and may
  still be carried out. Without `wait=`, the call returns once the request is published.
- **The answer is not the outcome.** `choreography.resumed` says that the handler runs
  again. If it fails again, the engine asks the recovery handler again. It may stop
  again, with a new stop id.
- **A resume answers one stop.** A resolution answers every open stop of the
  transaction.
- **Ask from a bus of your own.** An answer reaches one member of a consumer group. A
  process that joins a service's group takes events from it. A process that only
  operates uses `create_event_bus("redis", observer=True)`, as the CLI does.

The fact records who answered, and the note. The unified saga log keeps it too, if
there is one.
