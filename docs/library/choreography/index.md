# Saga choreography

This guide shows how to write the participants of a choreography and start a
transaction. In a choreography there is no coordinator. Each service reacts to events
and publishes its own, and a failure makes every service undo its part.
[Orchestration and choreography](../../concepts/orchestration-and-choreography.md#how-sagaz-applies-it)
compares the two styles and says when to choose this one.

## Write the participants

A participant is a `ChoreographedSaga`. Each `@on_event` method handles one event type,
and the `@compensate` method for the same type undoes it:

```python
from sagaz.choreography import ChoreographedSaga, Event, compensate, on_event


class Inventory(ChoreographedSaga):
    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        await stock.reserve(event.data["order_id"])
        await self.emit("inventory.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        await stock.release(event.data["order_id"])


class Payments(ChoreographedSaga):
    @on_event("inventory.reserved")
    async def charge(self, event: Event) -> None:
        await gateway.charge(event.data["order_id"], event.data["amount"])  # may raise
        await self.emit("payment.charged", event.data)

    @compensate("inventory.reserved")
    async def refund(self, event: Event) -> None:
        await gateway.refund(event.data["order_id"])


class Shipping(ChoreographedSaga):
    @on_event("payment.charged")
    async def ship(self, event: Event) -> None:
        await self.emit("order.shipped", event.data)
```

A handler publishes its result with `self.emit()`. The new event continues the
transaction of the event being handled, so `emit()` works only inside a handler.
[The event envelope](../../reference/choreography-options.md#the-event-envelope) lists
the fields an event carries from hop to hop.

## Run an engine in each service

Each service runs a `ChoreographyEngine` on a bus that all services share:

```python
from sagaz.choreography import ChoreographyEngine, create_event_bus

bus = create_event_bus("kafka")            # or "redis" (Redis Streams), "rabbitmq", "memory"
engine = ChoreographyEngine(bus, choreography=checkout)
engine.register(Inventory())
await bus.start()
await engine.start()
```

`checkout` is the `Choreography` that every service shares. It says who handles and
emits each event type, and which completion events end a transaction. Pass the same one
to the tracker. An engine without a choreography checks nothing, and no event ever
completes its transactions. [Share the protocol](protocol.md) shows how to declare it.

In production each participant is its own service, with its own saga log.
[Run participants as services](services.md) shows how.

## Start a transaction

`begin()` publishes the first event and gives the transaction a new correlation id:

```python
orders = ChoreographedSaga(name="orders")
engine.register(orders)
await orders.begin("order.created", {"order_id": "o-1", "amount": 40}, tenant="acme")
```

Pass your own `correlation_id`, such as a request id or an order id, to make `begin()`
safe to retry. A correlation id runs once per tenant, as a saga id does with
`Saga.run`. A second `begin()` with the same id raises `SagaAlreadyExistsError` before
anything is published. `allow_rerun=True` starts the transaction anyway.

The engine keeps this record with the participant's handled deliveries, so it lasts as
long as they do ([retention](services.md#prune-handled-deliveries)). Participant names
that start with `__sagaz_` are reserved.

## Write a participant without a subclass

`on()` builds the same participant from plain functions. It is the counterpart of
`Saga.add_step()` in orchestration. A handler and its compensation receive the event and
the participant, and publish through the participant:

```python
from sagaz.choreography import ChoreographedSaga, Event


async def reserve(event: Event, inventory: ChoreographedSaga) -> None:
    await stock.reserve(event.data["order_id"])
    await inventory.emit("inventory.reserved", event.data)


async def release(event: Event, inventory: ChoreographedSaga) -> None:
    await stock.release(event.data["order_id"])


inventory = ChoreographedSaga(name="inventory").on("order.created", reserve, compensation=release)
engine.register(inventory)
```

`on()` returns the participant, so calls chain. Handlers may be sync or async. Use one
style per participant. `register()` subscribes to the event types the participant
knows at that moment. These raise `SagaDefinitionError`:

- `on()` on a class that has `@on_event` handlers;
- two handlers for one event type, in either style;
- `on()` after `engine.register()`.

## Wait for several events: joins

Declare a join when a participant needs two events of one transaction, such as the
order and its payment. Its handler runs once, with all the events, when the last one
arrives. The events may arrive in any order:

```python
from sagaz.choreography import compensate, join_key, on_all

class Fulfilment(ChoreographedSaga):
    @on_all({"order.created", "payment.received"}, within=timedelta(hours=4))
    async def ship(self, events: dict[str, Event]) -> None:
        await self.emit("order.packed", {"order": events["order.created"].data["order"]})

    @compensate(join_key({"order.created", "payment.received"}))
    async def recall(self, event: Event) -> None:
        ...  # event.data maps each event type to its event's data

fulfilment.on_all({"order.created", "payment.received"}, ship, recall)  # without a subclass
```

What a join guarantees:

- **Durable.** The participant state keeps each event of the join, as it keeps actions.
  A restart between the two events loses nothing. Every built-in state keeps them. A
  custom state must implement `actions()`, or `engine.register()` refuses the
  participant.
- **Once.** A duplicate counts once. When two replicas on one state receive the last
  events at the same time, one of them runs the handler. If the process dies while the
  handler runs, the redelivery of the last event runs it again once its claim expires.
- **A window.** With `within`, the first event starts a deadline. It uses the
  participant's or the engine's
  [deadline policy](deadlines.md#choose-the-policy-for-a-transaction-or-an-engine). If
  the join is still incomplete when it passes, the engine publishes
  `choreography.compensate` with `reason` `join incomplete` and `join` the join's name.
  The engine then ignores later events of the join.
- **Per tenant.** Events of two tenants never join, even with the same correlation id.
- **Retries.** `max_retries`, `timeout_seconds`, `retry` and `emits` work as on
  `@on_event`.
- **One handler per event type.** An event type that feeds a join has no other handler,
  and feeds one join only.

Declare the join in the shared protocol too: `Role(joins=[{"order.created",
"payment.received"}], compensates={join_key(...)})`. `register()` compares it with the
participant's `@on_all`. `check_graph()` reports a join that would wait forever
([joins in the protocol](../../reference/choreography-protocol.md#the-graph)).

Two sources that each `begin()` the same correlation id on one state are refused. A
blueprint that shows they converge on a join lets each of them begin it once
([convergent entry points](../../reference/choreography-protocol.md#convergent-entry-points)).
Without a blueprint, send the second event as a plain event on the bus.

## Run an orchestrated saga as a participant

Use `saga=` when a participant's work is an orchestrated saga:

```python
payments = ChoreographedSaga(name="payments").on(
    "stock.reserved", saga=PaymentSaga, emits={"payment.captured"},
    context=lambda event: {"total": event.data["total"]},  # default: event.data
)
```

The saga runs as one node of the choreography:

- its pivot is announced when its pivot step completes;
- it stops for a person when the saga does;
- it reports a compensation that failed inside the saga;
- a redelivered event reads the stored run instead of running it again;
- a later compensation undoes it as far as its pivot allows.

[A saga as a node](../../concepts/nesting.md) explains the contract. It also covers a
saga inside another saga's step.

## Next steps

| To… | Read |
|---|---|
| Retry a failed handler, and undo a transaction | [Retries and compensation](failures.md) |
| Keep an action that cannot be undone, and stop for a person | [Pivots and stops](pivots.md) |
| Compensate a transaction that takes too long | [Deadlines and late events](deadlines.md) |
| Run each participant as a FastAPI service with its own saga log | [Run participants as services](services.md) |
| See a transaction's status, draw the choreography, map it across services | [Follow transactions](status.md) |
| Declare and check what the participants agree on | [Share the protocol](protocol.md) |
| Isolate tenants and sign events | [Tenants and signed events](security.md) |
| Look up every option, default and validation rule | [Choreography options](../../reference/choreography-options.md) |
| Scale the tracker, read metrics, traces and analytics | [Running choreography](../../operations/choreography.md) |
