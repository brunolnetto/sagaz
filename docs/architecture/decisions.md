# Foundational decisions

The decisions Sagaz was built on (ADR-001 to ADR-010), with their rationale. Later
decisions each have a full record: see the
[Architecture Decision Records index](adr/README.md).

---

## ADR-001: Transactional Outbox Pattern

### Context

We need to ensure events are published reliably after saga steps complete, without distributed transaction coordination.

### Decision

Use the **Transactional Outbox Pattern**:
- Store events in the same database transaction as business data
- Separate worker polls and publishes events asynchronously

### Consequences

✅ **Pros:**
- Atomic: business data and events are consistent
- No distributed transactions needed
- Events survive application crashes

❌ **Cons:**
- At-least-once delivery (need consumer idempotency)
- Adds latency (async publishing)
- Requires polling (or CDC)

---

## ADR-002: FOR UPDATE SKIP LOCKED for Concurrency

### Context

Multiple workers need to process events without duplicating work.

### Decision

Use PostgreSQL's `FOR UPDATE SKIP LOCKED`:

```sql
SELECT * FROM saga_outbox
WHERE status = 'pending'
LIMIT 100
FOR UPDATE SKIP LOCKED
```

### Consequences

✅ **Pros:**
- No explicit distributed locks needed
- Workers never block each other
- PostgreSQL handles concurrency

❌ **Cons:**
- PostgreSQL-specific (not portable)
- High contention at scale (many workers, few events)

---

## ADR-003: Worker-based Publishing vs CDC

### Context

Two approaches to publish outbox events:
1. **Polling workers** - periodically query pending events
2. **CDC (Change Data Capture)** - stream DB changes via Debezium

### Decision

Use **polling workers** for simplicity.

### Rationale

| Factor | Polling | CDC |
|--------|---------|-----|
| Setup complexity | Low | High (Kafka Connect, Debezium) |
| Latency | Configurable (1s default) | Near real-time |
| Operational burden | Low | High |
| Throughput | 1-5K/sec | 10K+/sec |

### When to Switch to CDC

- Throughput > 5K events/sec needed
- Sub-100ms latency required
- Team has Kafka/Debezium expertise

> **Later:** CDC was added in v1.9.0 next to the polling worker, which stays the default
> ([ADR-011](adr/adr-011-cdc-support.md)).

---

## ADR-004: Consumer Inbox for Idempotency

### Context

With at-least-once delivery, consumers may receive duplicates.

### Decision

Implement **Consumer Inbox Pattern**:
- Store `event_id` in `consumer_inbox` table within consumer's transaction
- Check before processing; skip if already exists

### Consequences

✅ **Pros:**
- A processed event is skipped on redelivery, and its claim commits with the handler's database writes (#686); effects outside the database still need their own idempotency
- Works with any broker

❌ **Cons:**
- Requires database on consumer side
- Slight performance overhead

> **3.0.0 (2026-12):** the `consumer_inbox` table and the inbox methods of
> `PostgreSQLOutboxStorage` were removed (#700). `ConsumerInbox(saga_log, consumer_name)`
> records the event ids in the saga log's `saga_delivery`, on every log backend (memory,
> SQLite, PostgreSQL, Redis). `process_in_transaction` keeps the claim in the handler's
> transaction on `PostgreSQLSagaLogStore`. See [Consumer inbox](../library/messaging/consumer-inbox.md).

---

## ADR-005: Saga Compensation Order

### Context

When a saga fails, compensations must run. Two approaches:
1. **Reverse order** - compensate in LIFO order
2. **Dependency graph** - compensate based on dependencies

### Decision

Support **both**:
- Default: reverse order (simple, predictable)
- Optional: `CompensationGraph` for complex dependencies

### Example

```python
# Default: reverse order
saga.step("A").step("B").step("C")
# If C fails: compensate B, then A

# With graph: parallel + dependencies
graph = CompensationGraph()
graph.add_node("A", comp_a)
graph.add_node("B", comp_b)
graph.add_node("C", comp_c, depends_on=["A", "B"])
# Compensates A and B in parallel, then C
```

---

## ADR-006: Async-First Design

### Context

Modern Python applications are increasingly async for I/O concurrency.

### Decision

Make all public APIs **async-first**.

### Consequences

✅ **Pros:**
- Natural fit for I/O-bound saga steps
- Efficient worker polling
- Compatible with FastAPI, aiohttp, etc.

❌ **Cons:**
- Requires `asyncio` knowledge
- Sync users must wrap with `asyncio.run()`

---

## ADR-007: Pluggable Storage and Brokers

### Context

Different organizations use different infrastructure.

### Decision

Define **abstract base classes** for storage and brokers:

```python
class OutboxStorage(ABC):
    async def save_event(self, event): ...
    async def claim_batch(self, worker_id, size): ...

class MessageBroker(ABC):
    async def publish_event(self, event): ...
```

### Implementations

| Storage | Broker |
|---------|--------|
| PostgreSQL | RabbitMQ |
| In-Memory (testing) | Kafka |
| | In-Memory (testing) |

---

## ADR-008: JSON Payloads

### Context

Events need a serialization format.

### Decision

Use **JSON** for event payloads, stored as `JSONB` in PostgreSQL.

### Rationale

- Human-readable for debugging
- Native PostgreSQL indexing support
- Universal compatibility
- Schema evolution via JSON Schema (optional)

---

## ADR-009: Stateless Workers

### Context

Workers need to scale horizontally.

### Decision

Workers are **completely stateless**:
- No local caches
- Worker ID from environment/pod name
- All state in PostgreSQL

### Consequences

✅ **Pros:**
- Easy horizontal scaling
- Pod restarts are safe
- No coordination needed

---

## ADR-010: Dead Letter Queue

### Context

Some events may never succeed (bad data, downstream unavailable forever).

### Decision

After `max_retries` failures, move events to `DEAD_LETTER` status.

### Handling

1. Events stay in same table with `status = 'dead_letter'`
2. Alerting via Prometheus metrics
3. Manual review and replay via admin tooling

---

## Summary

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | Transactional Outbox | Reliable events without distributed TX |
| 2 | SKIP LOCKED | Safe concurrent processing |
| 3 | Polling vs CDC | Simplicity over raw throughput |
| 4 | Consumer Inbox | Deduplicated, transactional consumption |
| 5 | Flexible Compensation | Simple default, complex optional |
| 6 | Async-First | Modern Python patterns |
| 7 | Pluggable Backends | Infrastructure flexibility |
| 8 | JSON Payloads | Universal, debuggable |
| 9 | Stateless Workers | Horizontal scaling |
| 10 | Dead Letter Queue | Handle permanent failures |
