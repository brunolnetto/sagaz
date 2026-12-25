# Pivots and diagrams

## A point of no return across services

A payment cannot be taken back in a choreography either. Mark its handler `pivot=True`:
once it completes, a later failure no longer undoes what led to it.

The services are written without classes this time: `participant.on(event_type,
handler, compensation)`, where a handler is a function of the event and the participant.
Shipping fails after the payment. They run as in
[your first choreography](choreography.md), one FastAPI app each, from the folder
`docs/library/tour/code/choreography_pivot/`.

=== "payments.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/payments.py"
    ```

=== "inventory.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/inventory.py"
    ```

=== "shipping.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/shipping.py"
    ```

=== "orders.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/orders.py"
    ```

=== "tracker.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/tracker.py"
    ```

=== "checkout.py"

    ```python
    --8<-- "docs/library/tour/code/choreography_pivot/checkout.py"
    ```

`client.py` places one order and asks the tracker how it ended:

```python title="client.py"
--8<-- "docs/library/tour/code/choreography_pivot/client.py"
```

```bash
cd docs/library/tour/code/choreography_pivot
docker compose run --rm client
```

It prints:

```text
--8<-- "docs/library/tour/code/choreography_pivot/client.out"
```

What to notice:

- **Shipping fails after the payment,** so the transaction cannot be rolled back. The
  inventory service keeps the stock reserved (`kept by inventory`, and it never prints
  `inventory: stock released`): releasing it would contradict a payment that stands.
- **The transaction ends `partially_committed`,** the same status an orchestrated saga
  reports. Someone must act on it.
- **Each participant decides alone what to keep,** from the event's *lineage*: the list
  of actions an event descends from, which travels with every event.

## A diagram of the choreography

Nobody holds the whole picture of a choreography, so sagaz draws it from the blueprint
every service shares: the `Choreography` of `checkout.py`, which says what each role
handles, emits, compensates and pivots on. The drawing needs that blueprint and nothing
else, so this step is a plain script: no service, no bus, no Docker.

```python title="choreography_diagram.py"
--8<-- "docs/library/tour/code/choreography_diagram.py"
```

It prints a [Mermaid](https://mermaid.js.org) flowchart, shown here as rendered:

```mermaid
--8<-- "docs/library/tour/code/choreography_diagram.out"
```

The thick arrow is the pivot; the dashed one, what a request to compensate undoes.

A service can draw its own part the same way from what its participants declare (the
events they handle and, with `emits=`, the ones they publish): `engine.to_mermaid()`.

## Next

- [Pivots in a choreography](../choreography/pivots.md#mark-a-pivot): what is kept, exactly, and what to watch when upgrading services.
- [Examples](../examples/index.md): complete scenarios.
