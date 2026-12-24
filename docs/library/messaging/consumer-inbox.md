# Consumer Inbox Pattern

## Overview

The consumer inbox records, per tenant, consumer and event id, the events a consumer has
processed, so that a redelivery from an at-least-once broker is skipped (why a consumer
needs it is in [Idempotency and at-least-once delivery](../../concepts/idempotency.md)).

Since 3.0 those records are deliveries of the [unified saga log](../../reference/saga-log.md):
rows of `saga_delivery` (or keys of the Redis log) whose participant is the consumer's
name. A consumer outside any saga needs no saga transaction for it (#700). The 2.x
`consumer_inbox` table of `PostgreSQLOutboxStorage` is gone; `sagaz migrate unify` copies
its rows into `saga_delivery` (see the [migration guide](../../releases/migrating-to-3.0.md)).

What it guarantees depends on where the handler's writes go (#686):

| Method | Saga logs | The handler's database writes | A handler that fails | A redelivery after the commit |
|---|---|---|---|---|
| `process_in_transaction` | PostgreSQL | In the claim's transaction: committed with it, or not at all | Leaves no claim: the redelivery runs it again | Skipped; its writes exist once |
| `process_idempotent` | memory, SQLite, PostgreSQL, Redis | Outside it (the handler gets the payload only) | Releases its reservation: the redelivery runs it again. A process that dies leaves the reservation to expire after `lease` | Skipped. A crash between the handler's own commit and the finish runs it again: at least once |

Neither method covers effects outside the database (an HTTP call, an email, a message to
another broker): see [the limitations](../../concepts/idempotency.md#limitations).

## How It Works

`process_in_transaction` claims the event in `saga_delivery` and runs the handler in one
database transaction of the saga log's PostgreSQL database; ack the message to the broker only after it returns. The steps, and why
acking after the commit is what makes the pair safe, are in
[How Sagaz applies it](../../concepts/idempotency.md#how-sagaz-applies-it).

## Usage

### Basic Setup

```python
from datetime import timedelta

from sagaz.core.outbox import ConsumerInbox
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

log = PostgreSQLSagaLogStore("postgresql://localhost/db")

inbox = ConsumerInbox(log, "order-service")  # one name per service
# process_idempotent reserves an event for `lease` (default 5 minutes) while it runs:
inbox = ConsumerInbox(log, "order-service", lease=timedelta(minutes=10))
```

`ConsumerInbox` takes a `SagaLogStore`. Passing an outbox storage, as in 2.x, raises a
`TypeError` that points at the migration guide.

### Processing Messages

```python
async def create_order(payload: dict, conn) -> dict:
    # Write through `conn`: it is the claim's transaction.
    await conn.execute(
        "INSERT INTO orders (id, amount) VALUES ($1, $2)",
        payload["order_id"], payload["amount"],
    )
    return {"order_id": payload["order_id"], "status": "created"}

async for message in consumer:
    event_id = message.headers.get("message_id") or message.key

    result = await inbox.process_in_transaction(
        event_id=event_id,
        source_topic=message.topic,
        event_type="OrderCreated",
        payload=message.value,
        handler=create_order,
    )
    if result is None:
        logger.info(f"Duplicate message {event_id}, skipped")

    await consumer.commit()  # ack after the database commit, never before
```

The handler's tables must be in the saga log's database. To commit the claim with work
of your own, pass a connection to that database whose transaction you manage; the inbox
then neither opens nor commits one:

```python
async with pool.acquire() as conn, conn.transaction():
    await inbox.process_in_transaction(
        event_id, topic, "OrderCreated", payload, create_order, connection=conn
    )
    await conn.execute("UPDATE consumer_offsets SET ...")  # committed with the claim
```

`process_idempotent(event_id, topic, type, payload, handler)` keeps the 2.x signature
and works on every saga log: the handler gets the payload only. The event is reserved
for `lease` while the handler runs and finished after it succeeds. A handler that raises
releases the reservation, so the redelivery is handled at once; a process that dies in
the handler leaves the reservation to expire, and the redelivery after `lease` is
handled. Set `lease` longer than the handler can take. A copy of the event that arrives
while another is reserved is skipped (the reserved copy is acked only if it succeeds).
The handler's own writes are not in a transaction with the claim, so it may run more
than once: make it idempotent. With `connection=...` it claims in that connection's
transaction, as `process_in_transaction` does.

`process_in_transaction` needs a saga log that can hand out a transaction:
`PostgreSQLSagaLogStore`. Other logs (and the encrypted wrapper) are refused with a
`TypeError`.

`source_topic` and `event_type` are not stored: a delivery is keyed by tenant, consumer
and event id. `event_type` labels the metrics.

## Database Schema

The inbox uses the saga log's delivery table (PostgreSQL shown; SQLite has the same
columns):

```sql
CREATE TABLE saga_delivery (
    tenant_id     TEXT        NOT NULL DEFAULT 'default',
    participant   TEXT        NOT NULL,  -- the consumer name
    event_id      TEXT        NOT NULL,  -- the producer's event id
    consumed_at   TIMESTAMPTZ NOT NULL,
    claimed_until TIMESTAMPTZ,           -- reserved while handled; NULL: finished
    PRIMARY KEY (tenant_id, participant, event_id)
);
```

A consumer name shares this table with the choreography participants: do not give a
consumer the name of a choreographed saga.

## Configuration

### Consumer Name

Each microservice should have a unique consumer name:

```python
# ✅ CORRECT - Unique per service
order_service_inbox = ConsumerInbox(log, "order-service")
inventory_service_inbox = ConsumerInbox(log, "inventory-service")
notification_service_inbox = ConsumerInbox(log, "notification-service")

# ❌ WRONG - Same name across services
inbox = ConsumerInbox(log, "my-service")  # All services share!
```

### Event ID Selection

The event ID must be:
1. **Unique** - Different for each event
2. **Stable** - Same value on redelivery
3. **Available** - Present in every message

```python
# ✅ CORRECT - Stable, unique ID from producer
event_id = message.headers['message_id']  # From outbox event_id
event_id = message.key.decode()           # Kafka message key
event_id = payload['event_id']            # From payload

# ❌ WRONG - Not stable across redeliveries
event_id = str(uuid.uuid4())              # New on each delivery!
event_id = message.offset                 # Changes on rebalance
```

## Monitoring

### Prometheus Metrics

```python
# Total events processed (first time)
sagaz_inbox_processed_total{consumer_name, event_type}

# Total duplicates skipped
sagaz_inbox_duplicates_total{consumer_name, event_type}

# Processing duration histogram
sagaz_inbox_processing_duration_seconds{consumer_name, event_type}
```

### Grafana Queries

```promql
# Duplicate rate
rate(sagaz_inbox_duplicates_total[5m]) /
(rate(sagaz_inbox_processed_total[5m]) + 
 rate(sagaz_inbox_duplicates_total[5m]))

# Average processing time
avg(rate(sagaz_inbox_processing_duration_seconds_sum[5m]) /
    rate(sagaz_inbox_processing_duration_seconds_count[5m]))

# Events by consumer
sum by (consumer_name) (
  rate(sagaz_inbox_processed_total[5m])
)
```

## Maintenance

### Cleanup Old Entries

Finished deliveries accumulate. Delete a consumer's old ones periodically (in the
current tenant scope; run it per tenant):

```python
# Run as a scheduled job (e.g., daily cron)
async def cleanup_old_inbox_entries():
    deleted = await inbox.cleanup_old_entries(older_than_days=7)
    logger.info(f"Cleaned up {deleted} old inbox entries")

# Or from a Kubernetes CronJob that runs this coroutine
# (sagaz ships no manifest for it)
```

It calls `SagaLogStore.delete_deliveries(consumer_name, before)`, which deletes finished
deliveries only (not reservations). A redelivery of a deleted event is processed again,
so keep entries longer than your broker can redeliver. On Redis, only deliveries
finished by 3.0 or later are found by it.

### Monitoring Inbox Growth

```sql
-- Deliveries per consumer
SELECT participant, COUNT(*) AS event_count, MIN(consumed_at) AS oldest_entry
FROM saga_delivery
GROUP BY participant
ORDER BY event_count DESC;
```

## Best Practices

### 1. Write Through the Claim's Connection

```python
# ✅ CORRECT - the handler's writes share the claim's transaction
async def handler(payload, conn):
    await conn.execute("INSERT INTO orders ...", payload["order_id"])

await inbox.process_in_transaction(event_id, topic, type, payload, handler)

# ❌ WRONG - a transaction of your own around process_idempotent does not contain
# its claim: the inbox uses the saga log's own connections
async with db.transaction():
    await inbox.process_idempotent(event_id, topic, type, payload, handler)
```

### 2. Use Stable Event IDs

```python
# ✅ CORRECT - Use producer's event_id
event_id = message.headers['message_id']

# ✅ CORRECT - Use message key
event_id = message.key

# ❌ WRONG - Generate new ID
event_id = str(uuid.uuid4())  # Different on redelivery!
```

### 3. Handle Handler Errors

```python
# Handler exceptions propagate automatically
async def risky_handler(payload, conn):
    if payload['amount'] < 0:
        raise ValueError("Negative amount")
    return await process_payment(payload, conn)

try:
    result = await inbox.process_in_transaction(
        event_id, topic, type, payload, risky_handler
    )
except ValueError as e:
    logger.error(f"Invalid payload: {e}")
    # The claim rolled back: don't ack the message, let it be redelivered
```

### 4. Multiple Consumers, Same Service

If you have multiple consumer instances:

```python
# ✅ CORRECT - Same consumer_name across instances
# All instances of order-service use "order-service"
inbox = ConsumerInbox(log, "order-service")

# This ensures deduplication works across all instances:
# - Instance 1 processes event → claims it in saga_delivery
# - Instance 2 receives duplicate → inbox check prevents reprocessing
```

## Integration Examples

### Kafka Consumer

```python
from aiokafka import AIOKafkaConsumer
from sagaz.core.outbox import ConsumerInbox

consumer = AIOKafkaConsumer(
    'orders',
    bootstrap_servers='localhost:9092',
    group_id='order-service',
    enable_auto_commit=False,  # commit after the inbox's transaction
)

inbox = ConsumerInbox(log, "order-service")

async def consume_messages():
    await consumer.start()
    try:
        async for msg in consumer:
            event_id = dict(msg.headers)["message_id"].decode()

            result = await inbox.process_in_transaction(
                event_id=event_id,
                source_topic=msg.topic,
                event_type="OrderCreated",
                payload=json.loads(msg.value),
                handler=process_order,  # async def process_order(payload, conn)
            )
            
            await consumer.commit()
    finally:
        await consumer.stop()
```

### RabbitMQ Consumer

```python
from aio_pika import connect_robust
from sagaz.core.outbox import ConsumerInbox

inbox = ConsumerInbox(log, "order-service")

async def on_message(message):
    async with message.process():
        event_id = message.message_id
        payload = json.loads(message.body)
        
        result = await inbox.process_in_transaction(
            event_id=event_id,
            source_topic=message.routing_key,
            event_type="OrderCreated",
            payload=payload,
            handler=process_order,  # async def process_order(payload, conn)
        )

connection = await connect_robust("amqp://localhost/")
channel = await connection.channel()
queue = await channel.declare_queue("orders")
await queue.consume(on_message)
```

## Error Handling

### Duplicate Detection

```python
# First delivery
result = await inbox.process_in_transaction(...)
# result = {"order_id": "123"}  (processed)

# Second delivery (duplicate)
result = await inbox.process_in_transaction(...)
# result = None  (skipped)
```

### Handler Failures

```python
async def failing_handler(payload, conn):
    raise ValueError("Something went wrong")

# Exception propagates to your code; the claim and the handler's writes roll back
try:
    await inbox.process_in_transaction(..., handler=failing_handler)
except ValueError:
    # Handle error (retry, DLQ, alert, etc.)
    pass
```

### Database Failures

```python
# Database connection lost during processing
try:
    await inbox.process_in_transaction(...)
except DatabaseError:
    # Transaction rolled back (including the claim)
    # Message not acked → will be redelivered
    # Next delivery will retry from scratch
    pass
```

## Troubleshooting

### High Duplicate Rate

```bash
# Check metrics
curl http://localhost:8000/metrics | grep inbox_duplicates

# Investigate cause:
# 1. Consumer crashes before ack?
# 2. Processing timeout too low?
# 3. Network issues?

# Check consumer logs
kubectl logs -f deployment/order-service | grep "Duplicate message"
```

### Inbox Table Growing Too Fast

```sql
-- Check growth rate
SELECT
    participant,
    COUNT(*) as total_events,
    COUNT(*) FILTER (WHERE consumed_at > NOW() - INTERVAL '1 day') as last_day,
    COUNT(*) FILTER (WHERE consumed_at > NOW() - INTERVAL '1 hour') as last_hour
FROM saga_delivery
GROUP BY participant;
```

```python
# Adjust cleanup frequency
# Run cleanup more often or with shorter retention
await inbox.cleanup_old_entries(older_than_days=3)  # Instead of 7
```

### Processing Stuck

With `process_in_transaction` the claim and the handler's writes commit in one
transaction, so an event still being processed has no visible row in `saga_delivery`. A
redelivery of it waits on that row's lock until the first transaction ends. Look for
long-running transactions instead:

```sql
-- Transactions open for more than 5 minutes
SELECT pid, NOW() - xact_start AS open_for, state, query
FROM pg_stat_activity
WHERE xact_start < NOW() - INTERVAL '5 minutes'
ORDER BY xact_start;
```

With `process_idempotent`, an event being processed is a row with `claimed_until` in the
future; one with `claimed_until` in the past belongs to a handler that died and is
handled on its next redelivery.

## Performance Considerations

### Inbox Check Performance

The inbox check is one `INSERT ... ON CONFLICT` on the primary key
`(tenant_id, participant, event_id)`: no separate lookup, and a duplicate is detected by
the key itself. `process_idempotent` adds a second statement after the handler (the
finish).

### Cleanup Performance

```sql
-- Cleanup with batching to avoid long locks (PostgreSQL has no DELETE ... LIMIT)
DELETE FROM saga_delivery
WHERE ctid IN (
    SELECT ctid FROM saga_delivery
    WHERE tenant_id = 'default' AND participant = 'order-service'
      AND claimed_until IS NULL
      AND consumed_at < NOW() - INTERVAL '7 days'
    LIMIT 10000  -- Batch delete; repeat until it deletes 0 rows
);
```

`inbox.cleanup_old_entries()` deletes in one statement, without batching.

## Summary

**Key Points:**
- ✅ Deduplicates in the saga log's `saga_delivery`, on every saga log backend; a failed handler leaves no claim and a processed event is skipped. On PostgreSQL, `process_in_transaction` commits the handler's writes together with the claim
- ✅ Automatic duplicate detection
- ✅ Database-backed idempotency
- ✅ Works across consumer instances
- ✅ Minimal performance overhead

**When to Use:**
- ✅ Critical business operations (payments, inventory)
- ✅ Non-idempotent operations
- ✅ Multi-instance consumers

**Best Practices:**
- ✅ Use stable event IDs from producer
- ✅ Clean up old entries regularly
- ✅ Monitor duplicate rates
- ✅ One consumer_name per microservice

**Next Steps:**
- Implement in staging environment
- Monitor duplicate detection rates
- Set up cleanup cron job
- Add alerting for high duplicate rates
