# Waiting for a person or a webhook

An order over budget needs a manager's approval. A payment provider calls back when the
bank has settled. The answer comes in minutes or days, so the saga must wait without
holding anything open.

Use a [choreography](choreography/index.md) for it. One participant publishes a request, and the
transaction goes on when an event answers it. In between:

- **no handler runs**, so there is nothing to keep alive or to poll;
- **the deadline is in the participants' state**: if no answer comes, the transaction is
  undone.

An orchestrated step that waits holds its run open, and a restart loses the wait.

```mermaid
flowchart LR
    orders -->|approval.requested| approvals
    approvals -->|order.approved| shipping
    approvals -->|order.refused| orders
```

`approvals` is the part you write: it stores the requests, and publishes the one answer
each gets. A person, or a provider's webhook, answers with `POST /approvals/{reference}`.

The example is four services, each a FastAPI app of its own with its own saga log:
`orders`, `approvals`, `shipping`, and a `tracker` that tells each order's status. They
share only the bus, a Redis stream.

## Run it

Save the files of [the source](#the-source) in a folder, and run, with Docker:

```bash
docker compose up -d --wait            # Redis and the four services
docker compose run --rm client submit  # three orders wait for their answer
```

```text
--8<-- "docs/library/examples/code/approval/submit.out"
```

The orders wait with no handler running. Stop and start the participants, then answer:

```bash
docker compose restart orders approvals shipping
docker compose run --rm client answer
```

```text
--8<-- "docs/library/examples/code/approval/answer.out"
```

`docker compose logs orders shipping` shows the goods released and the orders sent.
`docker compose down -v` removes the containers and what they stored. Until sagaz 3.0 is
on PyPI, build the image from a commit of the repository:
`SAGAZ_SOURCE=https://github.com/brunolnetto/sagaz/archive/<commit>.tar.gz docker compose up -d --wait`.

## What to get right

**Store the whole request event.** `approvals` keeps `event.to_dict()`, and answers with
`Event(...).caused_by(request)`. The answer then continues the transaction: its
correlation id, tenant, deadline and lineage. An event built by hand with only the
correlation id has no lineage: participants log a warning, and if a
[pivot](choreography/pivots.md#mark-a-pivot) follows, what was done before the answer is undone instead
of kept.

**Decide who may answer before you record anything** (`403` otherwise), and put who, when
and why in the answer's data. It is then in every log and tracker that sees the event.

**Let one statement decide.** `UPDATE ... WHERE answer IS NULL` records the first answer;
a second person is told what was decided. The client's `ana again` and `bob refuses` get
`order.approved by ana`.

**Publish the recorded answer every time.** A process may die after recording the answer
and before publishing it. So answering again publishes the stored event again, with the
same event id, and the participants drop it if they have seen it.

**A refusal fails a handler.** `orders` handles `order.refused` by raising, with
`max_retries=0`. That asks every participant to compensate at once, instead of at the
deadline.

**A late answer does nothing.** When the deadline passes, every participant compensates,
`approvals` too: it closes the request, and answers a late answer with `409`. A
participant that compensated ignores an answer that still arrives.

**Leave a margin before the deadline.** If the answer and the compensation cross, a
participant that the compensation has not reached yet acts on the answer. It undoes that
when the compensation arrives, unless its event completed the transaction: a completion
makes the participants forget what they would undo. So stop accepting answers a little
before the deadline when the step after the answer is the last one.

**Make the wait outlive the process.** Give each service's engine a `saga_log=` of its
own, and the approval service a table of its own. Here they are SQLite files in each
service's volume. With the in-memory state, a restart loses the deadline, and nothing ends
a transaction whose answer never comes.

On the saga log, what a participant publishes goes to the log's outbox first. The
engine's relay then puts it on the bus. `POST /orders` relays at once, so the request
reaches `approvals` without waiting for the relay's next round. Events published while a
service is down wait in its consumer group of the Redis stream. The service reads them
when it starts again.

**Each service runs its engine for the life of its app.** `choreography_lifespan(engine,
bus=events)` starts the bus and the engine with the FastAPI app, and stops them after it.
[Run the engine with a FastAPI app](choreography/services.md#run-the-engine-with-a-fastapi-app)
shows how.

**The tracker keeps a log of its own.** Each participant records on its own log, so the
tracker records every event it observes on its own log, with `records_events=True`. A
restarted tracker still knows every order; see
[Run the tracker as a service with its own log](choreography/status.md#run-the-tracker-as-a-service-with-its-own-log).

## A webhook

A provider's callback has the provider's id, not your correlation id. Store the request
under that id, as `req_77` in the example: `POST /orders` takes a `provider_id`, and
`approvals` stores the request under it. The provider's endpoint then checks the
signature and answers as `POST /approvals/{reference}` does:

```python
@app.post("/webhooks/payments")
async def payment_settled(request: Request) -> dict[str, str]:
    verify_signature(request)             # who may answer
    body = await request.json()
    return await answer(body["id"], Answer(approved=body["status"] == "settled", by="bank"))
```

Providers deliver a webhook again until they get a success response, and the same answer
twice is already harmless here. Record the provider's id **before** it can call back: if
you get the id from the call that creates the payment, a fast callback may arrive first.
An unknown id gets `404`, and the provider will try again.

## The source

```python title="protocol.py"
--8<-- "docs/library/examples/code/approval/protocol.py"
```

```python title="orders.py"
--8<-- "docs/library/examples/code/approval/orders.py"
```

```python title="approvals.py"
--8<-- "docs/library/examples/code/approval/approvals.py"
```

```python title="shipping.py"
--8<-- "docs/library/examples/code/approval/shipping.py"
```

```python title="tracker.py"
--8<-- "docs/library/examples/code/approval/tracker.py"
```

```python title="client.py"
--8<-- "docs/library/examples/code/approval/client.py"
```

```yaml title="docker-compose.yaml"
--8<-- "docs/library/examples/code/approval/docker-compose.yaml"
```

```dockerfile title="Dockerfile"
--8<-- "docs/library/examples/code/approval/Dockerfile"
```

## Going further

- [Saga choreography](choreography/index.md): deadlines, delivery guarantees and the durable state.
- [Orchestration and choreography](../concepts/orchestration-and-choreography.md): which one to choose.
