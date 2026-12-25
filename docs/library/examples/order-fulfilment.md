# Order fulfilment, choreographed

Four services fulfil an order without anyone in charge: `orders` announces it,
`inventory` reserves the stock, `payments` captures the money, `shipping` sends the
parcel. Each reacts to the previous one's event. A fifth service, `tracker`, follows
every order and tells its status.

```mermaid
flowchart LR
    orders -->|order.created| inventory
    inventory -->|stock.reserved| payments
    payments ==>|payment.captured| shipping
    shipping -->|order.shipped| orders
```

Each service is a FastAPI app of its own, run by uvicorn in its own container, with its
own saga log. The services share only the bus: a Redis stream.

The client places three orders, one for each way a transaction can end.

| Order | What happens | It ends |
|---|---|---|
| `o-1` | Everything works | `completed` |
| `o-2` | The card is declined | `rolled_back`: the stock is released |
| `o-3` | No carrier serves the address, after the payment was captured | `partially_committed`: the stock stays reserved |

## Run it

Save the files of [the source](#the-source) in a folder, and run, with Docker:

```bash
docker compose up -d --wait     # Redis and the five services
docker compose run --rm client  # places the three orders
```

```text
--8<-- "docs/library/examples/code/order_fulfilment/client.out"
```

`docker compose logs inventory` shows what a service did, and
`http://localhost:8005/transactions/o-2` the whole status of an order.
`docker compose down -v` removes the containers and the saga logs.

Until sagaz 3.0 is on PyPI, build the image from a commit of the repository:
`SAGAZ_SOURCE=https://github.com/brunolnetto/sagaz/archive/<commit>.tar.gz docker compose up -d --wait`.

## What to look at

**Each service is a FastAPI app that knows only its own events.** `inventory.py` handles
`order.created` and emits `stock.reserved`; it never mentions payments. `emits=`
declares what a handler publishes, which is what a
[diagram](../tour/choreography-pivots-and-diagrams.md#a-diagram-of-the-choreography) is drawn from.
`protocol.py` is what the services share: the `Choreography` they each play a part of,
and how to reach the bus.

**The engine lives as long as the app.** Each service registers its participant on a
`ChoreographyEngine`, and `choreography_lifespan(engine, bus=events)` starts the bus and
the engine with the app and stops them after it
([A participant as a FastAPI service](../choreography/services.md#run-the-engine-with-a-fastapi-app)).

**Each service reads every event.** The bus is a Redis stream that each service reads in
a consumer group named after it. A service that starts late, or restarts, reads what it
missed.

**The initiator is an endpoint.** `POST /orders` begins the transaction and returns
`202`: the order is under way, not done. The order id is the correlation id, so placing
the same order twice is refused with `409` instead of charging twice.

**Undoing is local too.** `Inventory.release` is the compensation of what `reserve` did.
For `o-2` the engine asks every participant to compensate, and inventory puts the book
back (`inventory undid ['order.created']`): the stock ends at 4 books, one sold to `o-1`.

**The payment is a pivot.** `@on_event("stock.reserved", pivot=True)` says a captured
payment is not taken back. So for `o-3`, where shipping fails *after* it, inventory
keeps its reservation: releasing the lamp would contradict a payment that stands. The
report says `inventory kept ['order.created']`, and the stock of lamps ends at 0.

**Retries differ per handler.** `capture` has `max_retries=0`: a declined card is not
worth trying again. `ship` gets one retry.

**Each service has its own saga log.** `saga_log=` is a SQLite file in the service's own
volume (in production, its own PostgreSQL database). It keeps what the participant did,
so a restarted service still knows what to undo, and holds each event with its outbox
message: the engine's relay puts them on the bus. Services do not share a log. The stock
and the payments are in memory, to keep the example short; a real service keeps them in
its own database.

**Someone watches the whole.** No participant sees a whole transaction; the `tracker`
service does. It gives each order's status (`GET /transactions/{order_id}`), and its
listener counts the outcomes (`GET /outcomes`): one of each. Each participant
records on a log of its own, so the tracker keeps one too and records there every event
it observes (`records_events=True`): a restarted tracker still knows every order. Its
listener's counts are in memory, to keep the example short.

**`partially_committed` needs a person.** The customer of `o-3` paid and got nothing.
sagaz reports it; your process decides what happens next
([an alert is ready](../../operations/alerting.md#sagas-that-need-a-person)).

## The source

```python title="protocol.py"
--8<-- "docs/library/examples/code/order_fulfilment/protocol.py"
```

```python title="orders.py"
--8<-- "docs/library/examples/code/order_fulfilment/orders.py"
```

```python title="inventory.py"
--8<-- "docs/library/examples/code/order_fulfilment/inventory.py"
```

```python title="payments.py"
--8<-- "docs/library/examples/code/order_fulfilment/payments.py"
```

```python title="shipping.py"
--8<-- "docs/library/examples/code/order_fulfilment/shipping.py"
```

```python title="tracker.py"
--8<-- "docs/library/examples/code/order_fulfilment/tracker.py"
```

```python title="client.py"
--8<-- "docs/library/examples/code/order_fulfilment/client.py"
```

```yaml title="docker-compose.yaml"
--8<-- "docs/library/examples/code/order_fulfilment/docker-compose.yaml"
```

```dockerfile title="Dockerfile"
--8<-- "docs/library/examples/code/order_fulfilment/Dockerfile"
```

## Going further

- [Saga choreography](../choreography/index.md): the full guide (deadlines, tenants, delivery guarantees).
- Kafka or RabbitMQ replace Redis Streams by changing `bus()` in `protocol.py`
  ([buses](../choreography/index.md)).
