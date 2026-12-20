# Optimistic Sending Pattern

## Overview

Optimistic sending is a performance optimization that attempts to publish events immediately after a transaction commits, rather than waiting for the polling worker. In the happy path the event's latency is one broker publish, instead of the wait for the worker's next poll (`OutboxConfig.poll_interval_seconds`, 1.0 s by default).

## How It Works

```
Traditional Flow:
1. Transaction commits (your write + outbox event)
2. Wait for the polling worker's next poll (up to poll_interval_seconds, 1.0 s by default)
3. Worker claims event
4. Worker publishes to broker
5. Event delivered

Optimistic Flow:
1. Transaction commits (your write + outbox event)
2. ⚡ Immediately attempt publish to broker
3. If SUCCESS: Mark as sent, done
4. If FAILURE: Leave for polling worker (safety net)
```

## Key Benefits

- **Lower latency** - one broker publish instead of waiting for the next poll
- **Failures fall back** - a failed or timed-out attempt leaves the row pending for the polling worker
- **Feature flag** - Can enable/disable easily
- **Full metrics** - Track success/failure rates

## Usage

### With SagaConfig

A `SagaConfig` with a broker does it for you: its outbox listener publishes each saga
event right after inserting it, with a publisher set by `OUTBOX_OPTIMISTIC` (default
`true`) and `OUTBOX_OPTIMISTIC_TIMEOUT_MS` (default `500`), read when the config is
built. It does so only when your process has connected the broker
(`await broker.connect()`); otherwise the event waits for the outbox worker, as before.

```python
import os

from sagaz import SagaConfig, configure
from sagaz.core.outbox import InMemoryBroker

os.environ["OUTBOX_OPTIMISTIC_TIMEOUT_MS"] = "200"  # usually set in the deployment
broker = InMemoryBroker()
await broker.connect()  # without it, the worker publishes every event
configure(SagaConfig(broker=broker))
```

Set `OUTBOX_OPTIMISTIC=false` to leave every event to the worker. The outbox worker
itself does not read these variables: it is the polling path.

### Basic Setup

```python
from sagaz.core.outbox import OptimisticPublisher
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage
from sagaz.core.outbox import KafkaBroker

# Initialize components
storage = PostgreSQLOutboxStorage("postgresql://localhost/db")
broker = KafkaBroker(bootstrap_servers="localhost:9092")

await storage.initialize()
await broker.connect()

# Create optimistic publisher
publisher = OptimisticPublisher(
    storage=storage,
    broker=broker,
    enabled=True,          # Feature flag
    timeout_seconds=0.5    # Aggressive timeout
)
```

### Publishing Events

The outbox row is atomic with your write only when both go through **the same
connection**. Pass it to `insert(connection=...)`: without it, the storage takes its own
pooled connection, and the event commits even if your transaction rolls back (see
[Execution guarantees](../../reference/execution-guarantees.md#what-commits-atomically)).

```python
# In your application code: one connection, one transaction
# (pool: your application's asyncpg pool, on the outbox's database)
async with pool.acquire() as conn, conn.transaction():
    # 1. Your business write
    await conn.execute("INSERT INTO orders (id, amount) VALUES ($1, $2)", order_id, 99.99)

    # 2. The outbox event, on the same connection
    event = OutboxEvent(
        saga_id=saga.saga_id,
        event_type="OrderCreated",
        aggregate_type="order",
        aggregate_id=order_id,
        payload={"order_id": order_id, "amount": 99.99},
        headers={"trace_id": trace_id}
    )
    await outbox_storage.insert(event, connection=conn)

    # 3. Both commit when the block ends, or neither does

# 4. AFTER commit succeeds, attempt optimistic publish
success = await publisher.publish_after_commit(event)

if success:
    logger.info("Published immediately")
else:
    logger.info("Will be picked up by the polling worker on its next poll")
```

## Configuration

```python
publisher = OptimisticPublisher(
    storage=storage,
    broker=broker,
    
    # Feature flag - disable in production if needed
    enabled=True,
    
    # Timeout for broker publish attempt
    # Keep this low to avoid blocking application
    timeout_seconds=0.5,  # 500ms max
)
```

## Monitoring

### Prometheus Metrics

```python
# Total attempts
sagaz_outbox_optimistic_send_attempts_total

# Successful immediate publishes
sagaz_outbox_optimistic_send_success_total

# Failures (will fallback to polling)
sagaz_outbox_optimistic_send_failures_total{reason="timeout|BrokerError"}

# Latency distribution
sagaz_outbox_optimistic_send_latency_seconds
```

### Grafana Queries

```promql
# Success rate
rate(sagaz_outbox_optimistic_send_success_total[5m]) / 
rate(sagaz_outbox_optimistic_send_attempts_total[5m])

# P99 latency
histogram_quantile(0.99, 
  rate(sagaz_outbox_optimistic_send_latency_seconds_bucket[5m])
)

# Failure rate by reason
sum by (reason) (
  rate(sagaz_outbox_optimistic_send_failures_total[5m])
)
```

## Best Practices

### 1. Always Call AFTER Commit

```python
# ❌ WRONG - Before commit
await publisher.publish_after_commit(event)
await db.commit()  # If this fails, event already published!

# ✅ CORRECT - After commit
await db.commit()
await publisher.publish_after_commit(event)
```

### 2. Don't Block on Failures

```python
# ✅ CORRECT - Non-blocking, fire and forget
success = await publisher.publish_after_commit(event)
# Continue immediately, don't retry here

# ❌ WRONG - Blocking retry loop
while not await publisher.publish_after_commit(event):
    await asyncio.sleep(1)  # Blocks application!
```

### 3. Use Aggressive Timeouts

```python
# ✅ CORRECT - Fast timeout, fallback quickly
publisher = OptimisticPublisher(
    storage, broker,
    timeout_seconds=0.5  # 500ms max
)

# ❌ WRONG - Long timeout blocks application
publisher = OptimisticPublisher(
    storage, broker,
    timeout_seconds=5.0  # Too long!
)
```

### 4. Feature Flag for Safety

```python
# OUTBOX_OPTIMISTIC (true/false) and OUTBOX_OPTIMISTIC_TIMEOUT_MS, as SagaConfig reads them
publisher = OptimisticPublisher.from_env(storage, broker)

# or from an OutboxConfig (optimistic_publish, optimistic_timeout_ms)
publisher = OptimisticPublisher.from_config(storage, broker, OutboxConfig.from_env())
```

## Failure Handling

### Automatic Fallback

If optimistic publish fails for ANY reason:
- Event remains in "pending" status
- Polling worker will pick it up
- No manual intervention needed

The event is not lost, but it can be **published twice**. `publish_after_commit()`
publishes without claiming the row, so a worker that claims the still-pending row at the
same moment publishes it too, and a crash (or a failed status update) after the broker
accepted the event leaves the row pending for the worker. A timeout can also fire after
the broker accepted the event. Delivery is at least once: consumers deduplicate on
`event_id`, for example with the [consumer inbox](consumer-inbox.md).

### Common Failure Scenarios

```python
# 1. Broker timeout
# → Event picked up by worker on its next poll (it may have reached the broker anyway)

# 2. Broker connection error
# → Event picked up by worker on its next poll

# 3. Network partition
# → Event picked up by worker when network recovers

# 4. Application crash after commit but before optimistic send
# → Event picked up by worker on next poll
```

## Performance Tuning

### Baseline Performance

| Path | Latency after commit |
|--------|-------|
| Traditional (polling) | up to one poll interval (1.0 s by default) while the worker keeps up |
| Optimistic (success) | one broker publish, bounded by `timeout_seconds` |
| Optimistic (failure) | `timeout_seconds` at most, then up to one poll interval (fallback) |

There is no benchmark of optimistic sending; the measured polling lag (median about half
the poll interval at 1,000 events/s) is in
[CDC and the outbox](../../operations/performance/cdc-outbox.md). Measure the success rate
in your environment with the metrics above.

### When to Disable

Consider disabling if:
- Broker is unstable (>10% failure rate)
- Application latency is not critical
- Troubleshooting message delivery issues

## Troubleshooting

### High Failure Rate

```bash
# Check metrics: the process that runs your sagas records them, not the outbox worker
curl http://<your-service>:<metrics-port>/metrics | grep optimistic_send_failures

# Check if broker is healthy
kubectl get pods -l app=kafka
kubectl logs -f kafka-0

# Temporarily disable, in the services that run sagas
export OUTBOX_OPTIMISTIC=false
```

### Messages Not Being Published

```bash
# 1. Check if optimistic send succeeded
# Look for sagaz_outbox_optimistic_send_success_total

# 2. If not, check if worker is running
kubectl get pods -l app=outbox-worker

# 3. Check worker logs
kubectl logs -f deployment/outbox-worker

# 4. Check pending count
SELECT COUNT(*) FROM saga_outbox WHERE status='pending';
```

## Kubernetes Configuration

Set the variables on the Deployment of the service that runs your sagas (the outbox
worker does not read them):

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: order-service-config
data:
  # Publish right after the commit (true/false)
  OUTBOX_OPTIMISTIC: "true"

  # Timeout of that publish, in milliseconds
  OUTBOX_OPTIMISTIC_TIMEOUT_MS: "500"
```

## Example: Complete Flow

```python
from sagaz import Saga
from sagaz.core.outbox import OutboxEvent, OptimisticPublisher
from sagaz.core.storage import PostgreSQLSagaStorage
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage
from sagaz.core.outbox import KafkaBroker

# Setup
saga_storage = PostgreSQLSagaStorage("postgresql://localhost/db")
outbox_storage = PostgreSQLOutboxStorage("postgresql://localhost/db")
pool = await asyncpg.create_pool("postgresql://localhost/db")  # your application's pool
broker = KafkaBroker(bootstrap_servers="localhost:9092")
publisher = OptimisticPublisher(outbox_storage, broker, enabled=True)

# Execute saga and publish event
async def process_order(order_id: str, amount: float):
    # 1. Execute saga
    saga = OrderSaga()
    result = await saga.execute(order_id=order_id, amount=amount)
    
    # 2. Transaction: the order row + the outbox event, on one connection.
    # (A saga's own state is saved by the saga; for state and event in one
    # transaction, use the unified saga log.)
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("UPDATE orders SET status = $1 WHERE id = $2", saga.status, order_id)

        event = OutboxEvent(
            saga_id=saga.saga_id,
            event_type="OrderCreated",
            aggregate_type="order",
            aggregate_id=order_id,
            payload={
                "order_id": order_id,
                "amount": amount,
                "saga_id": saga.saga_id,
                "status": saga.status
            }
        )
        await outbox_storage.insert(event, connection=conn)

    # 3. Optimistic publish (after commit)
    success = await publisher.publish_after_commit(event)
    
    return {
        "saga_id": saga.saga_id,
        "order_id": order_id,
        "published_immediately": success
    }
```

## Summary

**Key Points:**
- ✅ Lower latency in the happy path: no wait for the next poll
- ✅ Failures fall back to the polling worker automatically
- ⚠️ An event can be published twice: consumers must deduplicate on `event_id`
- ✅ Feature flag for safe rollout
- ✅ Full metrics and monitoring

**When to Use:**
- ✅ Latency-sensitive applications
- ✅ High-throughput systems
- ✅ Stable infrastructure

**When NOT to Use:**
- ❌ Unstable broker (>10% failures)
- ❌ Already meeting SLA without it
- ❌ Debugging message delivery issues

**Next Steps:**
- Enable in staging environment
- Monitor success rate metrics
- Gradually roll out to production
- Set up alerts for high failure rate
