# Webhook Status Tracking

## Overview

All Sagaz web framework integrations (FastAPI, Flask, Django) provide automatic status tracking for webhook-triggered sagas. Each webhook invocation receives a unique **correlation ID** that can be used to query the status and outcome of triggered sagas.

## Architecture

```
┌─────────────┐
│  Webhook    │ POST /webhooks/order_created
│  Request    │ {"order_id": "ORD-001", ...}
└──────┬──────┘
       │
       ▼
┌──────────────────────────────────────────────────┐
│  1. Generate correlation_id                       │
│  2. Return 202 Accepted immediately               │
│  3. Process event in background                   │
└──────┬───────────────────────────────────────────┘
       │
       ▼
┌──────────────────────────────────────────────────┐
│  Background Processing:                           │
│  • Fire event via trigger engine                  │
│  • Map correlation_id → saga_id(s)                │
│  • Check if saga already exists (idempotency)     │
│  • Start new sagas or return existing saga_ids    │
└──────┬───────────────────────────────────────────┘
       │
       ▼
┌──────────────────────────────────────────────────┐
│  Saga Execution:                                  │
│  • Sagas run asynchronously in background         │
│  • Their state is recorded on the saga log        │
│  • The status endpoint reads it from there        │
└───────────────────────────────────────────────────┘
```

## Status Lifecycle

Webhook events progress through these statuses:

1. **`queued`** - Event received, queued for processing
2. **`processing`** - Event being processed to trigger sagas
3. **`triggered`** - Sagas started in background (still running)
4. **Final states:**
   - **`completed`** - All triggered sagas succeeded
   - **`completed_with_failures`** - Some sagas succeeded, some failed
   - **`failed`** - All sagas failed or webhook processing error

### Where the status is kept

For each correlation ID, the integration records the webhook's status, its source, the
IDs of the sagas it triggered and, if firing the event failed, the error. It does not copy
the sagas' outcomes: the status endpoint reads each saga's state when it is called.

**With saga storage configured** (`SagaConfig(storage=...)`), the record is saved in that
storage, under the reserved saga name
`__sagaz_webhooks__` (saga ID `__sagaz_webhooks__:<correlation_id>`). Each triggered
saga's status is the one this process saw if it ran the saga, and otherwise is read live
from the saga log the sagas record on (`SagaConfig.saga_log`). So the status survives a
restart, and any process or replica using the same storage and saga log answers it,
whichever one received the webhook.
This works with every saga storage backend (memory, SQLite, PostgreSQL, Redis), since it
only saves and loads saga records. Like sagaz's other reserved records, these are not
removed by `cleanup_completed_sagas`; remove them with `cleanup_webhook_status` (see
[Retention](#retention)).

A saga counts as `completed` when its status on the log is `completed`, and as `failed`
when it is `failed`, `rolled_back` or `partially_committed`; its error is the first step
error recorded with it. Any other status (still running, waiting) leaves the webhook `triggered`.

**Without storage**, the record is kept in the memory of the process that received the
webhook, and a listener records the outcome of the sagas that process runs. That fallback
is per process: it is lost on restart and not shared between replicas or worker
processes. It is bounded: it keeps the 10 000 most recently updated correlation IDs and
evicts the oldest (a status request for an evicted ID answers 404). Change the bound per
process:

```python
from sagaz.integrations.webhook_status import configure_webhook_status

configure_webhook_status(max_entries=50_000)
```

If the storage cannot be written or read, the integration logs a warning and answers from
this process's record.

### Retention

Run `cleanup_webhook_status` from your scheduler, next to the storage's other retention
methods (`cleanup_completed_sagas`, `archive_sent_events`, `ConsumerInbox.cleanup_old_entries`). It deletes the
webhook records last updated before the cutoff whose webhook is finished: firing the event
failed, it triggered no saga (this covers records left `queued` or `processing` by a
process that stopped), or each saga it triggered is `completed`, `failed`, `rolled_back` or
`partially_committed`, or on neither the saga log nor the storage. A record whose sagas
are still running is kept. It returns how many records it deleted.

```python
from datetime import timedelta

from sagaz.integrations.webhook_status import cleanup_webhook_status

# The configured storage; records older than 7 days (the default, DEFAULT_WEBHOOK_RETENTION).
await cleanup_webhook_status()

# An explicit storage, and an age or a cutoff datetime.
await cleanup_webhook_status(storage, older_than=timedelta(days=30))
```

It finds the records with `list_sagas(saga_name="__sagaz_webhooks__")` and removes them
with `delete_saga_state`, so it works on every saga storage backend. Run it after
`cleanup_completed_sagas`, or with a longer age: a record whose sagas were deleted counts
as finished. The status of a deleted correlation ID answers 404. Without storage there is
nothing to clean: the in-process records are bounded (below).

`get_webhook_status(correlation_id)` (in each integration module) returns this process's
record only; `await load_webhook_status(correlation_id)` (in
`sagaz.integrations.webhook_status`) returns what the status endpoint uses, storage
included.

## Where the sagas run

**FastAPI** processes the event in a background task of the request, on the server's
event loop; the sagas it triggers keep running on that loop.

**Flask and Django** views are synchronous. The integration runs sagaz on one event loop
in a daemon thread it owns (`sagaz-integration-loop`), started at the first webhook: the
view records the webhook as `queued`, hands the event to that loop and answers 202 at
once, and the sagas the event triggers run there to completion after the response. Every
WSGI thread of the process shares the loop (handing work to it is thread-safe), and so does
the status endpoint, so storage clients bound to an event loop (such as asyncpg pools) are
always used from the same one. In a process forked after the loop started (for example a
preloading Gunicorn), the loop is started again in the child. At interpreter exit, running
sagas get 10 seconds to finish, then they are cancelled; with saga storage, their state
stays in it for recovery.

Steps run on that loop, so a step that blocks (synchronous I/O) delays the other sagas of
the process: make blocking steps `async` or run them in a thread.

## API Usage

### Trigger Webhook

```bash
curl -X POST http://localhost:8000/webhooks/order_created \
  -H "Content-Type: application/json" \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
```

**Response** (202 Accepted):
```json
{
  "status": "accepted",
  "source": "order_created",
  "message": "Event queued for processing",
  "correlation_id": "abc-123-xyz-456"
}
```

### Check Status

```bash
curl http://localhost:8000/webhooks/order_created/status/abc-123-xyz-456
```

**Response** (while running):
```json
{
  "correlation_id": "abc-123-xyz-456",
  "source": "order_created",
  "status": "triggered",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "message": "Event triggered 1 saga(s), waiting for completion"
}
```

**Response** (after completion):
```json
{
  "correlation_id": "abc-123-xyz-456",
  "source": "order_created",
  "status": "completed",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "saga_statuses": {
    "17cbf86e-5a16-5029-b416-c385b19f0d8e": "completed"
  },
  "message": "All 1 saga(s) completed successfully"
}
```

**Response** (after failure):
```json
{
  "correlation_id": "def-456-uvw-789",
  "source": "order_created",
  "status": "failed",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "saga_statuses": {
    "17cbf86e-5a16-5029-b416-c385b19f0d8e": "failed"
  },
  "saga_errors": {
    "17cbf86e-5a16-5029-b416-c385b19f0d8e": "Payment declined: $1500.0 exceeds limit"
  },
  "message": "Saga execution failed"
}
```

## Idempotency Handling

When a saga is configured with an `idempotency_key`, multiple webhook invocations with the same key will NOT create duplicate sagas:

```python
@trigger(
    source="order_created",
    idempotency_key="order_id",  # Deduplication based on order_id
    max_concurrent=10,
)
def handle_order_created(self, event: dict) -> dict | None:
    return {"order_id": event["order_id"], ...}
```

**Behavior:**
- First webhook with `order_id="ORD-001"` → Creates saga with deterministic saga_id
- Second webhook with `order_id="ORD-001"` → Returns existing saga_id, does NOT run again
- Each webhook gets a unique correlation_id for tracking
- Status endpoint immediately shows the existing saga's current/final state

**Example:**

```bash
# First request
curl -X POST http://localhost:8000/webhooks/order_created \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
# → Returns correlation_id: "aaa-111"
# → Creates and runs saga

# Check status
curl http://localhost:8000/webhooks/order_created/status/aaa-111
# → status: "completed" (after saga finishes)

# Second request (SAME order_id)
curl -X POST http://localhost:8000/webhooks/order_created \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
# → Returns correlation_id: "bbb-222" (NEW correlation_id)
# → Returns SAME saga_id (no duplicate saga created)

# Check status
curl http://localhost:8000/webhooks/order_created/status/bbb-222
# → status: "completed" (immediately shows existing saga's status)
# → saga_ids: ["<same-saga-id>"]
```

## Limits

`@trigger(max_concurrent=N)` runs at most `N` of the trigger's sagas at once, and
`@trigger(rate_limit=R)` starts at most `R` per second. Both hold across every process
on the saga storage (PostgreSQL, SQLite, Redis); with the default in-memory storage they
hold per process.

- **Over `max_concurrent`**, an event is skipped and logged, not queued. A slot is given
  back when its saga ends, however it ends, or when its process died and its lease (60 s)
  expired.
- **Over `rate_limit`**, an event waits for its turn, at most `rate_limit_max_wait`
  seconds (default 60); past that it is refused and logged. The wait is in memory: an
  event waiting when the process stops is lost, after the webhook already answered 202.
- **An event whose saga already exists** (its `idempotency_key`) uses neither limit.
- **If the storage fails**, the event starts no saga, and the failure is logged.
- `0` or a negative value is refused when the trigger is declared.

## Custom Correlation IDs

Provide your own correlation ID for distributed tracing:

```bash
curl -X POST http://localhost:8000/webhooks/order_created \
  -H "X-Correlation-ID: my-trace-123" \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
```

The provided correlation ID (or the generated one) is:
- Returned in the response
- Used for status lookups
- Visible to the sagas the webhook triggers: their steps and listeners read it with
  `SagaContextManager.get("correlation_id")`
- Written in the integration's log lines for the webhook (`Webhook <source>
  (<correlation_id>) triggered sagas: [...]`)

```python
from sagaz.integrations import SagaContextManager


class OrderSaga(Saga):
    @action("charge")
    async def charge(self, ctx):
        correlation_id = SagaContextManager.get("correlation_id")
        logger.info(f"charging order {ctx['order_id']} ({correlation_id})")
        ...
```

It is not added to the saga's context or stored with the saga: a saga resumed later by
recovery, outside the webhook, does not see it.

## See Also

- Event Triggers Guide
- Idempotency Patterns  
- Distributed Tracing
- Production Deployment
