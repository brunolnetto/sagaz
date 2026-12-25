# Webhook status tracking

This guide shows how to follow the sagas that a webhook starts. The FastAPI, Flask and
Django integrations give each webhook call a **correlation ID**. You then ask a status
endpoint what became of the sagas the call triggered.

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
│  • The status endpoint reports their outcome      │
└───────────────────────────────────────────────────┘
```

## Call a webhook and check its status

Post the event:

```bash
curl -X POST http://localhost:8000/webhooks/order_created \
  -H "Content-Type: application/json" \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
```

The integration answers 202 Accepted at once, with the correlation ID:

```json
{
  "status": "accepted",
  "source": "order_created",
  "message": "Event queued for processing",
  "correlation_id": "abc-123-xyz-456"
}
```

Ask for the status with that ID:

```bash
curl http://localhost:8000/webhooks/order_created/status/abc-123-xyz-456
```

While the sagas run:

```json
{
  "correlation_id": "abc-123-xyz-456",
  "source": "order_created",
  "status": "triggered",
  "saga_ids": ["17cbf86e-5a16-5029-b416-c385b19f0d8e"],
  "message": "Event triggered 1 saga(s), waiting for completion"
}
```

After they complete:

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

After a failure, `saga_errors` gives each failed saga's error:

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

### The statuses

1. **`queued`:** the event was received and waits to be processed.
2. **`processing`:** the event is firing its triggers.
3. **`triggered`:** sagas started and are still running.
4. A final status:
   - **`completed`:** every triggered saga succeeded;
   - **`completed_with_failures`:** some sagas succeeded and some failed;
   - **`failed`:** every saga failed, or processing the webhook failed.

A saga counts as `completed` when its status is `completed`. It counts as `failed` when
its status is `failed`, `rolled_back` or `partially_committed`, and its error is the
first step error recorded with it. Any other status, such as running or waiting, leaves
the webhook `triggered`.

## Pass your own correlation ID

Send `X-Correlation-ID` to use your own ID, for example one from distributed tracing:

```bash
curl -X POST http://localhost:8000/webhooks/order_created \
  -H "X-Correlation-ID: my-trace-123" \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
```

The correlation ID, yours or a generated one, is:

- returned in the response;
- the key of the status lookup;
- visible to the triggered sagas: their steps and listeners read it with
  `SagaContextManager.get("correlation_id")`;
- written in the integration's log lines for the webhook:
  `Webhook <source> (<correlation_id>) triggered sagas: [...]`.

```python
from sagaz.integrations import SagaContextManager


class OrderSaga(Saga):
    @action("charge")
    async def charge(self, ctx):
        correlation_id = SagaContextManager.get("correlation_id")
        logger.info(f"charging order {ctx['order_id']} ({correlation_id})")
        ...
```

It is not added to the saga's context or stored with the saga. A saga that recovery
resumes later, outside the webhook, does not see it.

## Start each saga once

Give the trigger an `idempotency_key`. Webhook calls with the same key then do not start
duplicate sagas:

```python
@trigger(
    source="order_created",
    idempotency_key="order_id",
    max_concurrent=10,
)
def handle_order_created(self, event: dict) -> dict | None:
    return {"order_id": event["order_id"], ...}
```

- The first call with `order_id="ORD-001"` starts a saga with a deterministic saga id.
- A second call with the same `order_id` returns the existing saga id and does not run
  the saga again.
- Each call gets its own correlation ID.
- The status endpoint shows the existing saga's current or final state at once.

```bash
curl -X POST http://localhost:8000/webhooks/order_created \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
# → correlation_id "aaa-111"; starts and runs the saga

curl -X POST http://localhost:8000/webhooks/order_created \
  -d '{"order_id": "ORD-001", "amount": 99.99}'
# → correlation_id "bbb-222", the same saga id; no new saga

curl http://localhost:8000/webhooks/order_created/status/bbb-222
# → the existing saga's status, at once
```

## Limit how many sagas a trigger starts

`@trigger(max_concurrent=N)` runs at most `N` of the trigger's sagas at once.
`@trigger(rate_limit=R)` starts at most `R` per second. Both hold across every process
that shares a PostgreSQL, SQLite or Redis saga storage. With the default in-memory
storage, they hold per process.

- **Over `max_concurrent`**, an event is skipped and logged, not queued. A slot comes
  back when its saga ends, however it ends. It also comes back when its process died and
  its lease (60 s) expired.
- **Over `rate_limit`**, an event waits for its turn, at most `rate_limit_max_wait`
  seconds (default 60). Past that, it is refused and logged. The wait is in memory: an
  event still waiting when the process stops is lost, after the webhook already answered
  202.
- **An event whose saga already exists**, by its `idempotency_key`, uses neither limit.
- **If the storage fails**, the event starts no saga, and the failure is logged.
- `0` or a negative value is refused when the trigger is declared.

## Where the status is kept {#where-the-status-is-kept}

For each correlation ID, the integration records:

- the webhook's status and source;
- the ids of the sagas it triggered;
- the error, if firing the event failed.

It does not copy the sagas' outcomes: the status endpoint looks them up when it is
called.

**With a saga storage configured** (`SagaConfig(storage=...)`), the record is saved in
that storage, under the reserved saga name `__sagaz_webhooks__`. Its saga id is
`__sagaz_webhooks__:<correlation_id>`. The record survives a restart, and any process or
replica on the same storage answers for it, whichever one received the webhook. Every
saga storage backend works: memory, SQLite, PostgreSQL and Redis.

The status endpoint looks up each saga's outcome in the saga storage, then in the
memory of its own process. The storage no longer receives saga state, which is on the
[saga log](../state/unified-saga-log.md). So in practice, only the process that ran a
saga reports its outcome. A replica that did not run it shows the webhook as
`triggered`.

**Without a storage**, the record is kept in the memory of the process that received the
webhook, and a listener records the outcome of the sagas that process runs. The record
is lost on restart and not shared between replicas or worker processes. The process
keeps the 10 000 most recently updated correlation IDs and evicts the oldest. A status
request for an evicted ID answers 404. Change the bound per process:

```python
from sagaz.integrations.webhook_status import configure_webhook_status

configure_webhook_status(max_entries=50_000)
```

If the storage cannot be written or read, the integration logs a warning and answers
from the process's own record.

Two functions read a record:

- `get_webhook_status(correlation_id)`, in each integration module, returns the
  process's own record only;
- `await load_webhook_status(correlation_id)`, in `sagaz.integrations.webhook_status`,
  returns what the status endpoint uses, storage included.

## Delete old status records {#retention}

Run `cleanup_webhook_status` from your scheduler, next to the other retention methods:
`cleanup_completed_sagas`, `archive_sent_events` and
`ConsumerInbox.cleanup_old_entries`. It returns how many records it deleted.

```python
from datetime import timedelta

from sagaz.integrations.webhook_status import cleanup_webhook_status

# The configured storage; records older than 7 days (DEFAULT_WEBHOOK_RETENTION).
await cleanup_webhook_status()

# An explicit storage, and an age or a cutoff datetime.
await cleanup_webhook_status(storage, older_than=timedelta(days=30))
```

It deletes the records last updated before the cutoff whose webhook is finished. A
webhook is finished when:

- firing the event failed;
- it triggered no saga, which covers records left `queued` or `processing` by a process
  that stopped;
- or each saga it triggered is `completed`, `failed`, `rolled_back` or
  `partially_committed` in the storage, or not in the storage at all.

It keeps a record whose sagas are still running in the storage. Since saga state is no
longer in the storage, choose an age longer than your sagas can run.

`cleanup_completed_sagas` does not remove these reserved records. `cleanup_webhook_status`
finds them with `list_sagas(saga_name="__sagaz_webhooks__")` and removes them with
`delete_saga_state`, so it works on every saga storage backend. A deleted correlation ID
answers 404. Without a storage, there is nothing to clean: the records in memory are
bounded.

## Know where the sagas run

**FastAPI** processes the event in a background task of the request, on the server's
event loop. The sagas it triggers keep running on that loop.

**Flask and Django** views are synchronous, so the integration runs sagaz on its own
event loop:

- The loop runs in a daemon thread, `sagaz-integration-loop`, started at the first
  webhook.
- The view records the webhook as `queued`, hands the event to the loop and answers 202
  at once. The triggered sagas run there to completion after the response.
- Every WSGI thread of the process shares the loop, and so does the status endpoint.
  Handing work to the loop is thread-safe. So storage clients bound to an event loop,
  such as asyncpg pools, are always used from the same loop.
- In a process forked after the loop started, such as a preloading Gunicorn worker, the
  loop starts again in the child.
- At interpreter exit, running sagas get 10 seconds to finish, then they are cancelled.
  Their state stays on the saga log for recovery.

Steps run on that loop, so a step that blocks on synchronous I/O delays the process's
other sagas. Make blocking steps `async`, or run them in a thread.
