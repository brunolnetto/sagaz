# Consumer Inbox Pattern

## Overview

A broker delivers each message **at least once**. The consumer inbox records, per
tenant, consumer and event id, the events a consumer has processed, so that a
redelivery is skipped. It is the consumer-side complement of the transactional outbox.

What it guarantees depends on where the handler's writes go (#686):

| Method | The handler's database writes | A handler that fails | A redelivery after the commit |
|---|---|---|---|
| `process_in_transaction` | In the inbox's transaction: committed with the claim, or not at all | Leaves no claim: the redelivery runs it again | Skipped; its writes exist once |
| `process_idempotent` | Outside it (the handler gets the payload only) | Leaves no claim: the redelivery runs it again (with `PostgreSQLOutboxStorage`; see below for other storages) | Skipped. A crash between the handler's own commit and the claim's runs it again: at least once |

Neither method makes effects outside the database exactly once: an HTTP call, an email
or a message to another broker cannot join the transaction, and needs its own
idempotency key or outbox.

## Problem Statement

Message brokers typically provide **at-least-once delivery**:
- Messages may be delivered multiple times
- Consumer crashes before ack → message redelivered
- Network issues → message redelivered
- Kafka rebalancing → message redelivered

**Without inbox:** Your business logic may execute multiple times, causing:
- Duplicate charges to customers
- Double inventory deductions
- Inconsistent state

**With inbox:** a processed event is recognized and skipped.

## How It Works

```
1. Receive message from broker
2. Begin a database transaction
   a. Claim the event: INSERT INTO consumer_inbox ... ON CONFLICT DO NOTHING
      - no row inserted: already processed → skip
      - a concurrent delivery of the same event waits here for the first one's outcome
   b. Run the handler, writing through the same connection
   c. Commit: the claim and the handler's writes together
3. Ack the message to the broker, only now
```

A failure in 2b or 2c rolls the claim back with everything else, so the redelivery is
processed. A crash after 2c but before 3 is a lost ack: the redelivery finds the claim
and is skipped. Sagaz cannot commit a broker offset and a database transaction
atomically; acking after the commit is what makes the pair safe.

## Usage

### Basic Setup

```python
from sagaz.core.outbox import ConsumerInbox
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage

storage = PostgreSQLOutboxStorage("postgresql://localhost/db")
await storage.initialize()

inbox = ConsumerInbox(storage=storage, consumer_name="order-service")  # one per service
```

### Processing Messages

```python
async def create_order(payload: dict, conn) -> dict:
    # Write through `conn`: it is the inbox's transaction.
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

To commit the claim with work of your own, pass the connection whose transaction you
manage; the inbox then neither opens nor commits one:

```python
async with pool.acquire() as conn, conn.transaction():
    await inbox.process_in_transaction(
        event_id, topic, "OrderCreated", payload, create_order, connection=conn
    )
    await conn.execute("UPDATE consumer_offsets SET ...")  # committed with the claim
```

`process_idempotent(event_id, topic, type, payload, handler)` keeps the 2.x signature:
the handler gets the payload only. Its claim is still held in a transaction and
committed after the handler succeeds, so a failed handler is retried; but the
handler's own writes are not in that transaction, so it may run more than once. Make
it idempotent.

The transactional path needs a storage with `inbox_transaction()`:
`PostgreSQLOutboxStorage`. `process_in_transaction` refuses another storage with a
`TypeError`; `process_idempotent` on such a storage only deduplicates, and its claim is
committed before the handler runs.

## Database Schema

The inbox uses a simple table for deduplication:

```sql
CREATE TABLE consumer_inbox (
    event_id            UUID NOT NULL,              -- Producer's event id
    consumer_name       VARCHAR(255) NOT NULL,      -- Service name
    source_topic        VARCHAR(255) NOT NULL,      -- Message source
    event_type          VARCHAR(255) NOT NULL,      -- For metrics
    payload             JSONB NOT NULL,             -- Event data
    consumed_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processing_duration_ms INTEGER,                 -- Performance tracking
    tenant_id           TEXT NOT NULL DEFAULT 'default',
    PRIMARY KEY (tenant_id, consumer_name, event_id) -- Deduplication key
);

-- Index for cleanup queries
CREATE INDEX idx_consumer_inbox_cleanup
    ON consumer_inbox (consumer_name, consumed_at);
```

## Configuration

### Consumer Name

Each microservice should have a unique consumer name:

```python
# ✅ CORRECT - Unique per service
order_service_inbox = ConsumerInbox(storage, "order-service")
inventory_service_inbox = ConsumerInbox(storage, "inventory-service")
notification_service_inbox = ConsumerInbox(storage, "notification-service")

# ❌ WRONG - Same name across services
inbox = ConsumerInbox(storage, "my-service")  # All services share!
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

The inbox table grows over time. Clean it up periodically:

```python
# Run as a scheduled job (e.g., daily cron)
async def cleanup_old_inbox_entries():
    deleted = await inbox.cleanup_old_entries(older_than_days=7)
    logger.info(f"Cleaned up {deleted} old inbox entries")

# Or from a Kubernetes CronJob that runs this coroutine
# (sagaz ships no manifest for it)
```

Cleanup is safe because:
- Duplicate deliveries unlikely after 7 days
- Only removes successfully processed events
- Can adjust retention based on your needs

### Monitoring Inbox Growth

```sql
-- Check inbox size
SELECT consumer_name, COUNT(*) as event_count
FROM consumer_inbox
GROUP BY consumer_name
ORDER BY event_count DESC;

-- Check oldest entries
SELECT consumer_name, MIN(consumed_at) as oldest_entry
FROM consumer_inbox
GROUP BY consumer_name;
```

## Best Practices

### 1. Write Through the Inbox's Connection

```python
# ✅ CORRECT - the handler's writes share the claim's transaction
async def handler(payload, conn):
    await conn.execute("INSERT INTO orders ...", payload["order_id"])

await inbox.process_in_transaction(event_id, topic, type, payload, handler)

# ❌ WRONG - a transaction of your own around process_idempotent does not contain
# its claim: the inbox uses its own connection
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
inbox = ConsumerInbox(storage, "order-service")

# This ensures deduplication works across all instances:
# - Instance 1 processes event → inserts to inbox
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

inbox = ConsumerInbox(storage, "order-service")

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

inbox = ConsumerInbox(storage, "order-service")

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
    # Transaction rolled back (including inbox insert)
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
    consumer_name,
    COUNT(*) as total_events,
    COUNT(*) FILTER (WHERE consumed_at > NOW() - INTERVAL '1 day') as last_day,
    COUNT(*) FILTER (WHERE consumed_at > NOW() - INTERVAL '1 hour') as last_hour
FROM consumer_inbox
GROUP BY consumer_name;
```

```python
# Adjust cleanup frequency
# Run cleanup more often or with shorter retention
await inbox.cleanup_old_entries(older_than_days=3)  # Instead of 7
```

### Processing Stuck

On PostgreSQL the claim, the handler's writes and `processing_duration_ms` commit in one
transaction, so an event still being processed has no visible row in `consumer_inbox`. A
redelivery of it waits on that row's lock until the first transaction ends. Look for
long-running transactions instead:

```sql
-- Transactions open for more than 5 minutes
SELECT pid, NOW() - xact_start AS open_for, state, query
FROM pg_stat_activity
WHERE xact_start < NOW() - INTERVAL '5 minutes'
ORDER BY xact_start;
```

## Performance Considerations

### Inbox Check Performance

The inbox check is one `INSERT ... ON CONFLICT DO NOTHING` on the primary key
`(tenant_id, consumer_name, event_id)`: no separate lookup, and a duplicate is detected by
the key itself.

### Cleanup Performance

```sql
-- Cleanup with batching to avoid long locks (PostgreSQL has no DELETE ... LIMIT)
DELETE FROM consumer_inbox
WHERE ctid IN (
    SELECT ctid FROM consumer_inbox
    WHERE consumer_name = 'order-service'
      AND consumed_at < NOW() - INTERVAL '7 days'
    LIMIT 10000  -- Batch delete; repeat until it deletes 0 rows
);
```

`inbox.cleanup_old_entries()` deletes in one statement, without batching.

## Summary

**Key Points:**
- ✅ On `PostgreSQLOutboxStorage`, a failed handler leaves no claim and a processed event is skipped; with `process_in_transaction` the handler's writes commit together with the claim. On a storage without `inbox_transaction()`, the claim commits before the handler runs, so a failed event is skipped on redelivery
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

See also: [Idempotency and at-least-once delivery](../../concepts/idempotency.md) in Concepts.
