# Webhook idempotency

What the webhook endpoints of the FastAPI, Flask and Django integrations do with a
trigger's `idempotency_key`: the checks, the answers, and how a duplicate is detected.
How to track a webhook's status is in
[Webhook status tracking](../library/integrations/webhook-status-tracking.md), and the
design of triggers in [ADR-025](../architecture/adr/adr-025-event-driven-triggers.md).

## The checks

A trigger declares its key as the name of a payload field:

```python
@trigger(source="order_created", idempotency_key="order_id")
def on_order(self, event):
    return {"order_id": event["order_id"], "amount": event["amount"]}
```

The key is checked at three points:

| When | Check | Result when it fails |
|---|---|---|
| A trigger is registered, at application start | The trigger declares an `idempotency_key` | A logged warning. The trigger still works, and each event starts a saga with a random id |
| A webhook request arrives | The JSON payload has the field that a trigger of the source names | `400 Bad Request`, before the event is accepted. Nothing is queued |
| The trigger engine fires the event | The key can be read from the event | `IdempotencyKeyMissingInPayloadError` |

The request check applies only when a trigger names a field. An `idempotency_key` given as
a callable is not checked at the request: the trigger engine computes it when it fires
the event.

The three integrations call the same function before they accept an event:
`missing_idempotency_key(source, payload)`, in `sagaz/integrations/_webhook_responses.py`.
It returns the body of the 400 answer, or `None`. They therefore answer the same way.
None of them applies a business rule of its own.

## Answers

| Trigger | Payload | Answer | Saga |
|---|---|---|---|
| No `idempotency_key` | Any | `202 Accepted` | Started with a random id |
| `idempotency_key="order_id"` | `{"order_id": "123"}` | `202 Accepted` | Started with a deterministic id |
| `idempotency_key="order_id"` | `{"amount": 100}` | `400 Bad Request` | None |
| `idempotency_key="order_id"` | `{"order_id": "123"}`, a second time | `202 Accepted` | None: the existing saga's id is recorded |

### 400 Bad Request

```json
{
  "status": "rejected",
  "source": "order_created",
  "error": "missing_idempotency_key",
  "message": "Required field 'order_id' is missing from payload",
  "details": {
    "saga": "OrderSaga",
    "required_field": "order_id",
    "payload_keys": ["amount"]
  },
  "help": "Include 'order_id' in your request payload to ensure idempotent processing"
}
```

`details.saga` is the saga class of the trigger, and `details.payload_keys` lists the
fields the payload has.

### 202 Accepted

An accepted event is recorded as queued and fired in the background:

```json
{
  "status": "accepted",
  "source": "order_created",
  "message": "Event queued for processing",
  "correlation_id": "abc-123-xyz"
}
```

`correlation_id` is the request's `X-Correlation-ID` header, or a generated id. The status
endpoint, `GET /webhooks/<source>/status/<correlation_id>`, reports what became of it:

```json
{
  "correlation_id": "abc-123-xyz",
  "source": "order_created",
  "status": "completed",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "saga_statuses": {
    "17cbf86e-5a16-5029-b416-c385b19f0d8e": "completed"
  },
  "message": "All 1 saga(s) completed successfully"
}
```

## Duplicates

The trigger engine turns the key's value into a deterministic saga id (UUID5). Before it
starts a saga, it looks that id up in the saga log the saga class records on
([unified saga log](../library/state/unified-saga-log.md)). If a transaction with that id
is there, it starts nothing and returns the existing id.

A duplicate request gets `202 Accepted` with its own correlation id. Its status names the
existing saga:

```json
{
  "correlation_id": "def-456-uvw",
  "source": "order_created",
  "status": "triggered",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "message": "Event triggered 1 saga(s), waiting for completion"
}
```

That status stays `triggered`. The endpoint learns a saga's outcome from the process that
ran it, and no saga ran for the second correlation id. A saga storage
(`SagaConfig.storage`) cannot add it either, because it holds no saga state. To see the
existing saga's outcome, read the saga itself: `sagaz saga show <saga id> --saga-log-url URL`.
