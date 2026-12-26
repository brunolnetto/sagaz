# Data flow

This page describes how data flows through Sagaz: an orchestrated run, the outbox, a
choreographed transaction and the consumer side. What commits atomically in each
configuration is in
[Execution guarantees](../reference/execution-guarantees.md#what-commits-atomically).

## Overview

An orchestrated saga is not one database transaction. Each step is a direct call into
your code, and each step's own writes commit on their own. Sagaz records the run
separately: each transition is one write to the saga log.

```mermaid
sequenceDiagram
    participant App as Application
    participant Saga as sagaz.Saga
    participant Code as Step code
    participant Store as Saga log
    participant Worker as Outbox worker

    App->>Saga: run(context)
    Saga->>Store: record the start (saga id runs once)
    Saga->>Code: step 1 action()
    Code-->>Saga: result (its own writes committed by the step)
    Saga->>Store: record step 1
    Saga->>Code: step 2 action()
    Code-->>Saga: result
    Saga->>Store: record step 2 and the outcome
    Saga-->>App: final context

    Worker->>Store: claim pending outbox events
    Worker->>Worker: publish, mark sent
```

---

## A run on the saga log

Every lifecycle transition is **one** `LogWrite`. It holds:

- the lifecycle event;
- the step's activity;
- the transaction's version-checked status change;
- the outbox messages of the events a `Publication` selects.

They commit together or not at all, and a write that fails stops the saga. A step's own
database writes are not part of that transaction.

```mermaid
sequenceDiagram
    participant Saga as sagaz.Saga
    participant Step as Step code
    participant Log as Saga log (one DB transaction per write)
    participant Worker as Outbox worker
    participant Broker

    Saga->>Log: LogWrite: SagaStarted + transaction row
    Saga->>Step: action()
    Step-->>Saga: result
    Saga->>Log: LogWrite: StepExecuted + activity (+ outbox message if published)
    Saga->>Log: LogWrite: SagaCompleted + status completed (+ outbox message)
    Worker->>Log: claim outbox messages
    Worker->>Broker: publish (at least once)
```

The log's tables and delivery rules are in the [saga log reference](../reference/saga-log.md).

---

## A failure with compensation

When step 2 fails after its retries, the completed steps are compensated in reverse
dependency order, and the saga ends `ROLLED_BACK`. If a compensation fails too, it ends
`FAILED`. After a completed pivot, it ends `PARTIALLY_COMMITTED` or stops in
`FORWARD_RECOVERY` (see the [saga state machine](diagrams/saga-state-machine.md)).

```mermaid
sequenceDiagram
    participant App
    participant Saga
    participant Step1 as Step 1
    participant Step2 as Step 2

    App->>Saga: run()
    Saga->>Step1: run step 1
    Step1->>Saga: action() ✓
    Saga->>Step2: run step 2
    Step2-->>Saga: action() ✗ FAILS
    Note over Saga: COMPENSATING
    Saga->>Step1: compensate step 1
    Step1->>Saga: compensation()
    Saga-->>App: SagaFailedError (status ROLLED_BACK)
```

---

## Outbox workers

Several workers process events at once, using `FOR UPDATE SKIP LOCKED`.

```mermaid
sequenceDiagram
    participant W1 as Worker 1
    participant W2 as Worker 2
    participant DB
    participant Broker

    W1->>DB: claim_batch()
    W2->>DB: claim_batch()
    DB->>W1: events [A, B]
    DB->>W2: events [C, D]<br/>(different via SKIP LOCKED)
    W1->>Broker: publish A
    W2->>Broker: publish C
    W1->>DB: mark A sent
    W1->>Broker: publish B
    W2->>DB: mark C sent
```

A worker that publishes an event and dies before marking it sent leaves it to be published
again: delivery is at least once.

---

## The outbox event's states

```mermaid
stateDiagram-v2
    [*] --> PENDING: Created by saga step

    PENDING --> CLAIMED: claim_batch()<br/>(FOR UPDATE SKIP LOCKED)

    CLAIMED --> SENT: publish_ok()
    CLAIMED --> FAILED: publish_fail()

    FAILED --> PENDING: retry_count < max<br/>(retry)
    FAILED --> DEAD_LETTER: retry_count >= max

    SENT --> [*]: done
    DEAD_LETTER --> [*]: manual review
```

---

## A choreographed transaction

There is no coordinator: each participant handles events from the bus and emits its own.

```mermaid
sequenceDiagram
    participant Orders
    participant Bus as Choreography bus
    participant Inventory
    participant Payments
    participant Tracker as ChoreographyTracker

    Orders->>Bus: begin("order.created")
    Bus->>Inventory: order.created
    Bus->>Tracker: order.created (executing)
    Inventory->>Inventory: handler runs, action recorded
    Inventory->>Bus: emit("stock.reserved")
    Bus->>Payments: stock.reserved
    Payments-->>Payments: handler fails after its retries
    Payments->>Bus: choreography.compensate
    Bus->>Inventory: choreography.compensate
    Bus->>Tracker: choreography.compensate (compensating)
    Inventory->>Inventory: undo its actions in this transaction
    Inventory->>Bus: choreography.compensated
    Bus->>Tracker: choreography.compensated (rolled_back)
```

How an emit reaches the bus depends on the participant state:

- **In memory:** the participant records the completed action, then publishes the event
  on the bus. These are two steps, so a crash in between loses one of them.
- **On the saga log** (`ChoreographyEngine(saga_log=...)`): one database transaction
  records the action, appends the event to the log and queues it in the outbox. The
  `ChoreographyRelay`, an `OutboxWorker` with an `EventBusBroker`, then publishes it on
  the bus, at least once.

Each participant deduplicates deliveries by event id. A participant that owns a deadline
publishes `choreography.compensate` when it expires (`DeadlineWatcher`). After a pivot, a
`choreography.pivoted` notice tells every participant which actions stay done. How to
write participants is in [Saga choreography](../library/choreography/index.md); the time
and ordering rules are in [Time axes](../reference/time-axes.md).

---

## Messages on the broker

The outbox broker publishes each event under its event type, with the event's
`aggregate_id` (the saga id unless set) as the message key. What ordering a broker then
gives, and under which conditions, is in
[Execution guarantees](../reference/execution-guarantees.md#ordering).

### RabbitMQ

```mermaid
graph LR
    Worker[Worker] -->|publish| Exchange["Exchange:<br/>sage.outbox (topic, by default)"]
    Exchange -->|routing key = event_type| Q1["Queues bound<br/>by consumers"]
```

### Kafka

```mermaid
graph TB
    Worker[Worker<br/>key = aggregate_id] -->|publish| Topic["Topic = event_type"]
    Topic --> P0["Partition 0"]
    Topic --> P1["Partition 1"]
    Topic --> P2["Partition 2"]
```

---

## The consumer inbox

The consumer inbox prevents duplicate processing on the consumer side, with the saga
log's `saga_delivery`. With `process_in_transaction`, the claim and the handler's database
writes commit together. Ack the message to the broker only after the method returned,
that is after the commit. Why this works is in
[Idempotency and at-least-once delivery](../concepts/idempotency.md).

```mermaid
sequenceDiagram
    participant C as Consumer Service
    participant I as saga_delivery
    participant B as Business Logic

    C->>I: receive event
    C->>I: BEGIN TX
    C->>I: INSERT delivery ... ON CONFLICT
    I->>C: inserted (new event)
    C->>B: process event (same connection)
    C->>I: COMMIT TX
    C->>C: ack to the broker

    Note over C,I: Same event received again
    C->>I: BEGIN TX
    C->>I: INSERT delivery ... ON CONFLICT
    I->>C: no row inserted (duplicate)
    Note over C: SKIP processing, ack
```

See [Consumer inbox](../library/messaging/consumer-inbox.md) for both processing methods.

---

## Performance

Measured throughput and latency are in the [benchmarking guide](../operations/performance/benchmarking.md)
and, for polling against CDC, in
[CDC outbox throughput and lag](../operations/performance/cdc-outbox.md).

---

## Next steps

- [Architecture Decisions](decisions.md) - Why we made these choices
- [Benchmarking Guide](../operations/performance/benchmarking.md) - How to measure performance
