# Optimistic sending

This guide shows how to publish an outbox event right after its transaction commits,
instead of waiting for the outbox worker's next poll. When the publish succeeds, the
event's latency is one broker publish. Without it, the event waits up to
`OutboxConfig.poll_interval_seconds` (1.0 s by default) for the worker.

```
Polling only:
1. Transaction commits (your write + outbox event)
2. Wait for the worker's next poll (up to poll_interval_seconds)
3. Worker claims the event
4. Worker publishes it to the broker

Optimistic:
1. Transaction commits (your write + outbox event)
2. Publish to the broker at once
3. Success: mark the event sent
4. Failure: leave it pending for the worker
```

A failed or timed-out attempt leaves the event pending, and the worker publishes it.
Nothing is lost, but an event can be published twice: see
[Make consumers deduplicate](#make-consumers-deduplicate).

## Use it with SagaConfig

A `SagaConfig` with a broker does it for you. Its outbox listener publishes each saga
event right after inserting it, when your process has connected the broker:

```python
import os

from sagaz import SagaConfig, configure
from sagaz.core.outbox import InMemoryBroker

os.environ["OUTBOX_OPTIMISTIC_TIMEOUT_MS"] = "200"  # usually set in the deployment
broker = InMemoryBroker()
await broker.connect()  # without it, the worker publishes every event
configure(SagaConfig(broker=broker))
```

Two variables control it, read when the config is built:

- `OUTBOX_OPTIMISTIC` (default `true`): `false` leaves every event to the worker.
- `OUTBOX_OPTIMISTIC_TIMEOUT_MS` (default `500`): the timeout of the publish.

Set them on the services that run sagas. The outbox worker does not read them: it is
the polling path. The [configuration reference](../../reference/configuration.md#optimistic-sending)
lists both. On Kubernetes, put them in the ConfigMap of the service's Deployment:

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: order-service-config
data:
  OUTBOX_OPTIMISTIC: "true"
  OUTBOX_OPTIMISTIC_TIMEOUT_MS: "500"
```

## Use it with your own outbox events

Create an `OptimisticPublisher` on the outbox storage and the broker:

```python
from sagaz.core.outbox import OptimisticPublisher
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage
from sagaz.core.outbox import KafkaBroker

storage = PostgreSQLOutboxStorage("postgresql://localhost/db")
broker = KafkaBroker(bootstrap_servers="localhost:9092")

await storage.initialize()
await broker.connect()

publisher = OptimisticPublisher(
    storage=storage,
    broker=broker,
    enabled=True,          # False leaves every event to the worker
    timeout_seconds=0.5,
)
```

It can also read its settings:

```python
# From OUTBOX_OPTIMISTIC and OUTBOX_OPTIMISTIC_TIMEOUT_MS, as SagaConfig does
publisher = OptimisticPublisher.from_env(storage, broker)

# From an OutboxConfig (optimistic_publish, optimistic_timeout_ms)
publisher = OptimisticPublisher.from_config(storage, broker, OutboxConfig.from_env())
```

Keep the timeout short, such as 0.5 s: the caller waits for it.

### Publish after the commit

Insert the event on the same connection as your write. Without `connection=`, the
storage takes its own pooled connection, and the event commits even if your transaction
rolls back. See
[what commits atomically](../../reference/execution-guarantees.md#what-commits-atomically).

```python
# pool: your application's asyncpg pool, on the outbox's database
async with pool.acquire() as conn, conn.transaction():
    await conn.execute("INSERT INTO orders (id, amount) VALUES ($1, $2)", order_id, 99.99)

    event = OutboxEvent(
        saga_id=order_id,
        event_type="OrderCreated",
        aggregate_type="order",
        aggregate_id=order_id,
        payload={"order_id": order_id, "amount": 99.99},
        headers={"trace_id": trace_id},
    )
    await outbox_storage.insert(event, connection=conn)
    # both commit when the block ends, or neither does

success = await publisher.publish_after_commit(event)
if not success:
    logger.info("The worker publishes it on its next poll")
```

Call `publish_after_commit()` only after the commit. Called before, it publishes an
event whose transaction may still roll back.

Do not retry a failed attempt in a loop: the worker publishes the event. A loop only
holds up your application.

The saga's own state is on the [saga log](../state/unified-saga-log.md). To publish its
lifecycle events in the same transaction as that state, use a `Publication` on the log.

## Make consumers deduplicate

`publish_after_commit()` publishes without claiming the row. So an event can reach the
broker twice:

- a worker can claim the still-pending row at the same moment and publish it too;
- a crash, or a failed status update, after the broker accepted the event leaves the row
  pending for the worker;
- a timeout can fire after the broker accepted the event.

Delivery is at least once. Consumers deduplicate on `event_id`, for example with the
[consumer inbox](consumer-inbox.md).

## Expect these latencies

| Path | Latency after the commit |
|--------|-------|
| Polling | Up to one poll interval (1.0 s by default), while the worker keeps up |
| Optimistic, success | One broker publish, bounded by `timeout_seconds` |
| Optimistic, failure | `timeout_seconds` at most, then up to one poll interval |

Optimistic sending has no benchmark. The measured polling lag is in
[CDC and the outbox](../../operations/performance/cdc-outbox.md): a median of about half
the poll interval at 1,000 events/s. Measure the success rate in your environment with
the metrics below.

## Monitor it

The process that runs your sagas records the
[optimistic publisher metrics](../../reference/metrics.md#optimistic-publisher), not the
outbox worker. Useful queries:

```promql
# Success rate
rate(sagaz_outbox_optimistic_send_success_total[5m]) /
rate(sagaz_outbox_optimistic_send_attempts_total[5m])

# P99 latency
histogram_quantile(0.99, rate(sagaz_outbox_optimistic_send_latency_seconds_bucket[5m]))

# Failures by reason
sum by (reason) (rate(sagaz_outbox_optimistic_send_failures_total[5m]))
```

Turn it off with `OUTBOX_OPTIMISTIC=false` when:

- the broker fails often, such as more than 10% of attempts;
- latency does not matter to the application;
- you are tracing a delivery problem.

When events are not published, check in this order:

1. `sagaz_outbox_optimistic_send_success_total`: did the optimistic publish succeed?
2. Is the outbox worker running? Read its logs.
3. How many events are pending: `SELECT COUNT(*) FROM saga_outbox WHERE status='pending';`
