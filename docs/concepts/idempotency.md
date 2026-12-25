# Idempotency and at-least-once delivery

A broker can deliver a message more than once, so a consumer must recognise one it has
already processed. This page explains why and how Sagaz does it; how to use the consumer
inbox is in [Consumer inbox](../library/messaging/consumer-inbox.md).

## The established idea

Message brokers typically provide **at-least-once delivery**. A message is delivered
again when:

- the consumer crashes before it acknowledges the message;
- the network fails;
- Kafka rebalances the consumer group.

**Without an inbox,** your business logic may run several times for one message. That
causes duplicate charges, double inventory deductions and inconsistent state.

**With an inbox,** the consumer recognises a processed message and skips it.

## How Sagaz applies it

The consumer inbox records the events a consumer has processed, per tenant, consumer and
event id, so that a redelivery is skipped. It is the consumer-side complement of the
transactional outbox. Each record is a delivery on the unified saga log
(`saga_delivery`), with the consumer's name as the participant. It is written without a
saga transaction.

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

That is `process_in_transaction`, on the PostgreSQL saga log. `process_idempotent` works
on every saga log, in three steps:

1. It reserves the event for a lease.
2. It runs the handler.
3. It finishes the delivery.

A handler that raises releases the reservation. A handler whose process died leaves the
reservation to expire. Either way, the redelivery is processed. The handler's writes are
not in the claim's transaction, so the handler runs at least once.

## Limitations

- Neither inbox method covers effects outside the database. An HTTP call, an email or a
  message to another broker cannot join the transaction. Each needs its own idempotency
  key or outbox.
- Sagaz cannot commit a broker offset and a database transaction atomically. Acking after
  the commit is what makes the pair safe.

What each configuration guarantees for delivery and deduplication is in
[Execution guarantees](../reference/execution-guarantees.md#delivery-and-deduplication).
