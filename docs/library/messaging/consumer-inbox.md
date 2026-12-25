# Consumer inbox

This guide shows how to make a consumer skip the events it has already processed. A
broker delivers each message at least once, so a consumer can receive the same event
twice. [Idempotency and at-least-once delivery](../../concepts/idempotency.md) explains
why a consumer needs an inbox.

The inbox records each processed event as a delivery on the
[saga log](../../reference/saga-log.md): a row of `saga_delivery`, or a key of the Redis
log. A delivery is keyed by tenant, consumer name and event id. A consumer outside any
saga needs no saga transaction for it.

## Choose a method

What the inbox guarantees depends on where the handler writes:

| Method | Saga logs | The handler's database writes | A handler that fails | A redelivery after the commit |
|---|---|---|---|---|
| `process_in_transaction` | PostgreSQL | In the claim's transaction: committed with it, or not at all | Leaves no claim: the redelivery runs it again | Skipped; its writes exist once |
| `process_idempotent` | memory, SQLite, PostgreSQL, Redis | Outside it: the handler gets the payload only | Releases its reservation: the redelivery runs it again | Skipped. A crash between the handler's own commit and the finish runs it again: at least once |

Neither method covers effects outside the database, such as an HTTP call, an email or a
message to another broker. See [the limitations](../../concepts/idempotency.md#limitations).

## Create the inbox

`ConsumerInbox` takes a saga log and the consumer's name:

```python
from datetime import timedelta

from sagaz.core.outbox import ConsumerInbox
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

log = PostgreSQLSagaLogStore("postgresql://localhost/db")

inbox = ConsumerInbox(log, "order-service")
inbox = ConsumerInbox(log, "order-service", lease=timedelta(minutes=10))  # default: 5 minutes
```

Give each service its own consumer name, and use the same name in every instance of a
service. The instances then share one set of deliveries: when one instance has
processed an event, the others skip it. Two services with the same name would skip each
other's events.

Consumer names share `saga_delivery` with choreography participants. Do not give a
consumer the name of a choreographed saga.

Passing an outbox storage instead of a saga log raises a `TypeError`.

## Process a message in the claim's transaction

`process_in_transaction` claims the event and runs the handler in one transaction of
the saga log's PostgreSQL database. The handler writes through the connection it
receives:

```python
async def create_order(payload: dict, conn) -> dict:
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

What to notice:

- It returns the handler's result, or `None` for an event already processed.
- Ack the message only after it returns.
  [How Sagaz applies it](../../concepts/idempotency.md#how-sagaz-applies-it) explains
  why this order makes the pair safe.
- The handler's tables must be in the saga log's database.
- It needs a saga log that can hand out a transaction: `PostgreSQLSagaLogStore`. Other
  logs and the encrypted wrapper raise a `TypeError`.
- A handler that raises rolls back its writes and the claim. The exception reaches your
  code. Do not ack the message, so the broker redelivers it. A lost database connection
  works the same way.

To commit the claim together with work of your own, pass a connection whose transaction
you manage. The inbox then neither opens nor commits a transaction:

```python
async with pool.acquire() as conn, conn.transaction():
    await inbox.process_in_transaction(
        event_id, topic, "OrderCreated", payload, create_order, connection=conn
    )
    await conn.execute("UPDATE consumer_offsets SET ...")  # committed with the claim
```

A transaction of your own around `process_idempotent` does not contain its claim: the
inbox uses the saga log's own connections. Pass `connection=` instead.

## Process a message on any saga log

`process_idempotent(event_id, topic, type, payload, handler)` works on every saga log.
The handler gets the payload only:

- The inbox reserves the event for `lease` while the handler runs, and marks it
  finished after the handler succeeds.
- A handler that raises releases the reservation, so the redelivery is handled at once.
- A process that dies in the handler leaves the reservation to expire. The redelivery
  after `lease` is handled. Set `lease` longer than the handler can take.
- A copy that arrives while another copy is reserved is skipped. The reserved copy is
  acked only if it succeeds.
- The handler's writes are not in a transaction with the claim, so the handler may run
  more than once. Make it idempotent.

With `connection=...`, it claims in that connection's transaction, as
`process_in_transaction` does.

## Pick the event id

The event id must be:

1. **unique:** different for each event;
2. **stable:** the same on every redelivery;
3. **present** in every message.

```python
# Stable ids from the producer
event_id = message.headers["message_id"]  # the outbox's event_id
event_id = message.key.decode()           # the Kafka message key
event_id = payload["event_id"]

# Not stable across redeliveries
event_id = str(uuid.uuid4())              # new on each delivery
event_id = message.offset                 # changes on rebalance
```

`source_topic` and `event_type` are not stored. `event_type` labels the metrics.

## Use it with Kafka or RabbitMQ

With Kafka, turn auto-commit off and commit after the inbox returns:

```python
from aiokafka import AIOKafkaConsumer
from sagaz.core.outbox import ConsumerInbox

consumer = AIOKafkaConsumer(
    "orders",
    bootstrap_servers="localhost:9092",
    group_id="order-service",
    enable_auto_commit=False,
)
inbox = ConsumerInbox(log, "order-service")

async def consume_messages():
    await consumer.start()
    try:
        async for msg in consumer:
            await inbox.process_in_transaction(
                event_id=dict(msg.headers)["message_id"].decode(),
                source_topic=msg.topic,
                event_type="OrderCreated",
                payload=json.loads(msg.value),
                handler=process_order,  # async def process_order(payload, conn)
            )
            await consumer.commit()
    finally:
        await consumer.stop()
```

With RabbitMQ, `message.process()` acks when the block exits without an error:

```python
from aio_pika import connect_robust
from sagaz.core.outbox import ConsumerInbox

inbox = ConsumerInbox(log, "order-service")

async def on_message(message):
    async with message.process():
        await inbox.process_in_transaction(
            event_id=message.message_id,
            source_topic=message.routing_key,
            event_type="OrderCreated",
            payload=json.loads(message.body),
            handler=process_order,
        )

connection = await connect_robust("amqp://localhost/")
channel = await connection.channel()
queue = await channel.declare_queue("orders")
await queue.consume(on_message)
```

## Delete old deliveries

Finished deliveries accumulate. Delete a consumer's old ones from a scheduled job, once
per tenant, since it works in the current tenant scope:

```python
async def cleanup_old_inbox_entries():
    deleted = await inbox.cleanup_old_entries(older_than_days=7)
    logger.info(f"Cleaned up {deleted} old inbox entries")
```

It calls `SagaLogStore.delete_deliveries(consumer_name, before)`, which deletes finished
deliveries only, not reservations. sagaz ships no Kubernetes CronJob for it.

A redelivery of a deleted event is processed again. Keep deliveries longer than your
broker can redeliver.

`cleanup_old_entries()` deletes in one statement. On a large PostgreSQL table, delete in
batches to avoid long locks:

```sql
-- Repeat until it deletes 0 rows (PostgreSQL has no DELETE ... LIMIT)
DELETE FROM saga_delivery
WHERE ctid IN (
    SELECT ctid FROM saga_delivery
    WHERE tenant_id = 'default' AND participant = 'order-service'
      AND claimed_until IS NULL
      AND consumed_at < NOW() - INTERVAL '7 days'
    LIMIT 10000
);
```

## Monitor the inbox

The inbox counts processed and duplicate events and times each one: see the
[consumer inbox metrics](../../reference/metrics.md#consumer-inbox). Useful queries:

```promql
# Share of deliveries that were duplicates
rate(sagaz_inbox_duplicates_total[5m]) /
(rate(sagaz_inbox_processed_total[5m]) + rate(sagaz_inbox_duplicates_total[5m]))

# Average processing time
avg(rate(sagaz_inbox_processing_duration_seconds_sum[5m]) /
    rate(sagaz_inbox_processing_duration_seconds_count[5m]))

# Events per consumer
sum by (consumer_name) (rate(sagaz_inbox_processed_total[5m]))
```

A high duplicate rate usually means consumers crash before they ack, or the broker's
processing timeout is too short.

To watch `saga_delivery` grow:

```sql
SELECT
    participant,
    COUNT(*) AS total_events,
    MIN(consumed_at) AS oldest_entry,
    COUNT(*) FILTER (WHERE consumed_at > NOW() - INTERVAL '1 day') AS last_day
FROM saga_delivery
GROUP BY participant
ORDER BY total_events DESC;
```

If it grows too fast, delete more often or keep deliveries for less time.

## Find a message that seems stuck

With `process_in_transaction`, the claim and the handler's writes commit together. An
event still being processed has no visible row in `saga_delivery`. A redelivery of it
waits on the row's lock until the first transaction ends. Look for long transactions:

```sql
SELECT pid, NOW() - xact_start AS open_for, state, query
FROM pg_stat_activity
WHERE xact_start < NOW() - INTERVAL '5 minutes'
ORDER BY xact_start;
```

With `process_idempotent`, an event being processed has `claimed_until` in the future.
A row with `claimed_until` in the past belongs to a handler that died. The next
redelivery handles it.

## The delivery table

The inbox uses the saga log's delivery table. PostgreSQL is shown; SQLite has the same
columns:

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

The claim is one `INSERT ... ON CONFLICT` on the primary key, so the key itself detects
a duplicate, with no separate lookup. `process_idempotent` adds one statement after the
handler to mark the event finished.
