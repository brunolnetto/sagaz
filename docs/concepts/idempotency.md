# Idempotency and at-least-once delivery

A broker can deliver a message more than once, so a consumer must recognise one it has
already processed. This page collects what the documentation says about it; how to use
the consumer inbox is in [Consumer inbox](../library/messaging/consumer-inbox.md).

## The established idea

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

## How Sagaz applies it

A broker delivers each message **at least once**. The consumer inbox records, per
tenant, consumer and event id, the events a consumer has processed, so that a
redelivery is skipped. It is the consumer-side complement of the transactional outbox.
Since 3.0 those records are deliveries of the unified saga log (`saga_delivery`, with
the consumer's name as the participant), written without a saga transaction.

```
1. Receive message from broker
2. Begin a transaction on the saga log's PostgreSQL database
   a. Claim the event: INSERT INTO saga_delivery ... ON CONFLICT (finished for good)
      - no row inserted: already processed → skip
      - a concurrent delivery of the same event waits here for the first one's outcome
   b. Run the handler, writing through the same connection
   c. Commit: the claim and the handler's writes together
3. Ack the message to the broker, only now
```

A failure in 2b or 2c rolls the claim back with everything else, so the redelivery is
processed. A crash after 2c but before 3 is a lost ack: the redelivery finds the claim
and is skipped.

That is `process_in_transaction`, on the PostgreSQL saga log. `process_idempotent`, on
every saga log, reserves the event for a lease instead, runs the handler, and finishes
the delivery after it: a handler that raises releases the reservation, and one whose
process died leaves it to expire, so either redelivery is processed. Its handler's
writes are not in the claim's transaction, so it runs at least once.

## Limitations

Neither inbox method (`process_in_transaction`, `process_idempotent`) covers effects
outside the database: an HTTP call, an email
or a message to another broker cannot join the transaction, and needs its own
idempotency key or outbox.

Sagaz cannot commit a broker offset and a database transaction
atomically; acking after the commit is what makes the pair safe.

What each configuration guarantees for delivery and deduplication is in
[Execution guarantees](../reference/execution-guarantees.md#delivery-and-deduplication).
