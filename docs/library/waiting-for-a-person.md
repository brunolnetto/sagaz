# Waiting for a person or a webhook

An order over budget needs a manager's approval. A payment provider calls back when the
bank has settled. The answer comes in minutes or days, so the saga must wait without
holding anything open.

Use a [choreography](choreography.md) for it. One participant publishes a request, and the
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
each gets.

## Run it

Save the [source](#the-source) as `approval.py` and run `python approval.py`:

```text
--8<-- "docs/library/examples/code/approval.out"
```

## What to get right

**Store the whole request event.** `approvals` keeps `event.to_dict()`, and answers with
`Event(...).caused_by(request)`. The answer then continues the transaction: its
correlation id, tenant, deadline and lineage. An event built by hand with only the
correlation id has no lineage: participants log a warning, and if a
[pivot](choreography.md#pivots) follows, what was done before the answer is undone instead
of kept.

**Decide who may answer before you record anything**, and put who, when and why in the
answer's data. It is then in every log and tracker that sees the event.

**Let one statement decide.** `UPDATE ... WHERE answer IS NULL` records the first answer;
a second person is told what was decided.

**Publish the recorded answer every time.** A process may die after recording the answer
and before publishing it. So answering again publishes the stored event again, with the
same event id, and the participants drop it if they have seen it.

**A refusal fails a handler.** `orders` handles `order.refused` by raising, with
`max_retries=0`. That asks every participant to compensate at once, instead of at the
deadline.

**A late answer does nothing.** When the deadline passes, every participant compensates,
`approvals` too: it closes the request, and can tell the person. A participant that
compensated ignores an answer that still arrives.

**Leave a margin before the deadline.** If the answer and the compensation cross, a
participant that the compensation has not reached yet acts on the answer. It undoes that
when the compensation arrives, unless its event completed the transaction: a completion
makes the participants forget what they would undo. So stop accepting answers a little
before the deadline when the step after the answer is the last one.

**Make the wait outlive the process.** Give the engine a `saga_log=` and the approval
service a table of its own. With the in-memory state, a restart loses the deadline, and
nothing ends a transaction whose answer never comes. On the saga log, what a participant
publishes goes to the log's outbox first, and the engine's relay puts it on the bus: the
example's `Orders.submit` relays at once, so an answer can follow it straight away.

## A webhook

A provider's callback has the provider's id, not your correlation id. Store the request
under that id, as `req_77` in the example. The endpoint then checks the signature and
calls `answer()`:

```python
async def payment_settled(request):
    verify_signature(request)             # who may answer
    body = await request.json()
    return await approvals.answer(body["id"], approved=body["status"] == "settled", by="bank")
```

Providers deliver a webhook again until they get a success response, and the same answer
twice is already harmless here. Record the provider's id **before** it can call back: if
you get the id from the call that creates the payment, a fast callback may arrive first.
Return an error for an unknown id, and the provider will try again.

## The source

```python title="approval.py"
--8<-- "docs/library/examples/code/approval.py"
```

## Going further

- [Saga choreography](choreography.md): deadlines, delivery guarantees and the durable state.
- [Orchestration and choreography](../concepts/orchestration-and-choreography.md): which one to choose.
