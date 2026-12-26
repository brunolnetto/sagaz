# Your first choreography

In a choreography there is no saga object that knows every step. Each service is a
**participant**: it handles the events it cares about and publishes its own. The
business transaction is the chain of events.

The services here are what they would be in production. Each one is a FastAPI app in its
own process and container, with its own saga log. They talk only through events on a
shared bus, a Redis stream. You run a step with Docker; see
[how the choreography steps run](index.md#how-the-choreography-steps-run).

## Three services and an order

The folder `docs/library/tour/code/choreography/` holds one module per service, and
`checkout.py`, the one thing they share: the protocol and how to reach the bus.

=== "checkout.py"

    ```python
    --8<-- "docs/library/tour/code/choreography/checkout.py"
    ```

=== "orders.py"

    ```python
    --8<-- "docs/library/tour/code/choreography/orders.py"
    ```

=== "inventory.py"

    ```python
    --8<-- "docs/library/tour/code/choreography/inventory.py"
    ```

=== "shipping.py"

    ```python
    --8<-- "docs/library/tour/code/choreography/shipping.py"
    ```

`client.py` places an order over HTTP and asks the orders service until it has shipped:

```python title="client.py"
--8<-- "docs/library/tour/code/choreography/client.py"
```

Run it from the step's folder; `docker compose run` starts Redis and the services first:

```bash
cd docs/library/tour/code/choreography
docker compose run --rm client
```

It prints:

```text
--8<-- "docs/library/tour/code/choreography/client.out"
```

Each service prints its part in its own log (`docker compose logs inventory shipping orders`):

```text
inventory: reserving book
shipping: sending book
orders: order o-1 is on its way
```

What to notice:

- **`@on_event` handles an event type;** `self.emit(...)` publishes the next one, in the
  same saga transaction: it keeps the correlation id.
- **Each engine has its own `saga_log=`.** The participant's state and the event are
  written in one database transaction. The engine's relay then publishes the event from
  the log's outbox; see
  [Choreography on the log](../state/unified-saga-log.md#choreography-on-the-log).
- **`begin()` starts a transaction.** `POST /orders` calls it; every event that follows
  carries its correlation id.
- **The participants do not know each other.** `Inventory` never mentions `Shipping`,
  and no service calls another over HTTP: they share only `checkout.py`.
- **`choreography_lifespan` runs the engine for the life of the app:** it starts the bus
  and the engine before the app takes requests, and stops them after. See
  [A participant as a FastAPI service](../choreography/services.md#run-the-engine-with-a-fastapi-app).
- **Each service reads the stream with its own consumer group,** so each sees every
  event. Kafka and RabbitMQ buses work the same way; the participants do not change.
- **`STATUS` is the orders service's own data,** kept in memory to stay short. The saga
  log records what sagaz needs, not the order's business state.

## When a participant fails

There is no central saga to undo things, so the engine of the service that failed
publishes a request to compensate, and every participant undoes what it did in that
transaction. A fourth service, the **tracker**, watches every event and tells the status
of a transaction, the one thing no single participant can know.

=== "inventory.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_compensation/inventory.py"
    ```

=== "payments.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_compensation/payments.py"
    ```

=== "tracker.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_compensation/tracker.py"
    ```

=== "orders.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_compensation/orders.py"
    ```

=== "checkout.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_compensation/checkout.py"
    ```

`client.py` places two orders and asks the tracker how each one ended:

```python title="client.py"
--8<-- "docs/library/tour/code/choreography_compensation/client.py"
```

```bash
cd docs/library/tour/code/choreography_compensation
docker compose run --rm client
```

It prints:

```text
--8<-- "docs/library/tour/code/choreography_compensation/client.out"
```

What to notice:

- **`@compensate("order.created")`** undoes the action taken on that event.
- **The second order:** payments declines it, and the inventory service, in another
  process, releases its reservation. Payments logs the failure; inventory prints
  `inventory: releasing book`.
- **The tracker is a service of its own,** with `GET /transactions/{correlation_id}`.
  The participants record on their own logs, so the tracker keeps a log of its own.
  With `records_events=True`, it records there every event it observes and derives each
  status from them. A restarted tracker keeps the statuses; see
  [Run the tracker as a service with its own log](../choreography/status.md#run-the-tracker-as-a-service-with-its-own-log).
- **`compensated_by`** has a report from every participant: what each one undid
  (`undone`) and what it kept.
- **Handlers are retried by default** (3 times), like orchestrated steps. Payments sets
  `max_retries=0` to fail at once.

## Next

- [Pivots and diagrams](choreography-pivots-and-diagrams.md).
- [Saga choreography](../choreography/index.md): the guide, with a page per task:
  [services and delivery](../choreography/services.md),
  [retries and compensation](../choreography/failures.md),
  [deadlines](../choreography/deadlines.md) and
  [tenants](../choreography/security.md).
