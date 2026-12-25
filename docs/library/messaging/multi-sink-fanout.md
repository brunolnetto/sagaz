# Multi-sink fan-out

This guide shows how to send a saga's events to several destinations at once, such as
analytics, a search index, a cache and a broker. Each destination is a `SagaListener` on
the saga.

Sagaz calls a saga's listeners **one after another**, in list order, for each hook. A
slow sink delays the sinks after it and the step that triggered the hook. With
`SagaConfig(listener_dispatch="queued")`, the calls go through a bounded queue instead.
They stay in order, and the step does not wait for them: see
[take listeners off the steps' path](../configuration.md#take-listeners-off-the-steps-path).

```
                          ┌─────────────────┐
                          │  Fluss/Iceberg  │  Real-time + Historical Analytics
                          │  (OLAP Sink)    │
                          └────────▲────────┘
                                   │
┌─────────────┐     ┌──────────────┼──────────────┐
│   Saga      │────▶│      SagaListeners          │
│  Executor   │     │  ┌─────────────────────┐    │
└─────────────┘     │  │ FlussAnalyticsListener   │────▶ Fluss
                    │  ├─────────────────────┤    │
                    │  │ ElasticsearchListener    │────▶ Elasticsearch (Search)
                    │  ├─────────────────────┤    │
                    │  │ RedisCacheListener       │────▶ Redis (Cache)
                    │  ├─────────────────────┤    │
                    │  │ OutboxSagaListener       │────▶ Kafka/RabbitMQ
                    │  ├─────────────────────┤    │
                    │  │ MetricsSagaListener      │────▶ Prometheus
                    │  └─────────────────────┘    │
                    └─────────────────────────────┘
```

## Register the listeners

```python
from sagaz import MetricsSagaListener, OutboxSagaListener, Saga, TracingSagaListener
from myapp.listeners import (
    AuditLogListener,
    ElasticsearchListener,
    FlussAnalyticsListener,
    RedisCacheListener,
)


class OrderSaga(Saga):
    # The class attribute replaces the config's logging, metrics and tracing listeners
    listeners = [
        # Core observability
        MetricsSagaListener(),             # or MetricsSagaListener(metrics=...)
        TracingSagaListener(),             # or TracingSagaListener(tracer=...)
        # Event publishing (outbox): not atomic with the saga's state
        OutboxSagaListener(storage=outbox_storage),
        # Analytics, search and cache sinks
        FlussAnalyticsListener(fluss_client=fluss),
        ElasticsearchListener(es_client=elasticsearch),
        RedisCacheListener(redis_client=redis),
    ]


saga = OrderSaga()
# Or add one to an instance, keeping the configured ones
saga.add_listener(AuditLogListener(audit_storage))
```

Three places take listeners:

- a saga class's `listeners` attribute replaces the configured logging, metrics and
  tracing listeners;
- `saga.add_listener()` adds one to an instance and keeps the configured ones;
- `SagaConfig(extra_listeners=[...])` adds listeners to every saga.

`OutboxSagaListener` inserts each event after the saga's state is recorded, so a crash in
between loses the event. To queue events in the same transaction as the state, use a
`Publication` on the [unified saga log](../state/unified-saga-log.md).

## Write a sink listener

Subclass `SagaListener` and override only the hooks you need. Their names and arguments
are those of `SagaListener` (`sagaz/core/listeners/_base.py`):

```python
from datetime import UTC, datetime
from typing import Any

from sagaz import SagaListener


def now() -> str:
    return datetime.now(UTC).isoformat()


class CustomSinkListener(SagaListener):
    """Template for a custom sink listener."""

    def __init__(self, sink_client: Any):
        self.sink = sink_client

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self.sink.write(
            {"event_type": "saga_started", "saga_id": saga_id, "saga_name": saga_name,
             "timestamp": now()}
        )

    async def on_step_success(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], result: Any
    ) -> None:
        await self.sink.write(
            {"event_type": "step_completed", "saga_name": saga_name, "step_name": step_name,
             "timestamp": now()}
        )

    async def on_step_failure(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        await self.sink.write(
            {"event_type": "step_failed", "saga_name": saga_name, "step_name": step_name,
             "error_type": type(error).__name__, "error_message": str(error),
             "timestamp": now()}
        )

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self.sink.write(
            {"event_type": "saga_completed", "saga_id": saga_id, "timestamp": now()}
        )

    async def on_saga_failed(
        self, saga_name: str, saga_id: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        await self.sink.write(
            {"event_type": "saga_failed", "saga_id": saga_id,
             "error_type": type(error).__name__, "timestamp": now()}
        )
```

The other hooks are `on_step_enter`, `on_compensation_start`, `on_compensation_complete`
and `on_compensation_failed`. The step hooks receive the saga name, not its id.

## Examples of sinks

### Elasticsearch (Search)

```python
from elasticsearch import AsyncElasticsearch


class ElasticsearchListener(SagaListener):
    """Index saga events in Elasticsearch for search."""

    def __init__(self, es_client: AsyncElasticsearch, index: str = "saga-events"):
        self.es = es_client
        self.index = index

    async def on_step_success(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], result: Any
    ) -> None:
        await self.es.index(
            index=self.index,
            document={
                "saga_name": saga_name,
                "step_name": step_name,
                "status": "completed",
                "@timestamp": now(),
            },
        )
```

### Redis (Cache)

```python
import redis.asyncio as redis


class RedisCacheListener(SagaListener):
    """Cache saga state in Redis for fast lookups."""

    def __init__(self, redis_client: redis.Redis, ttl: int = 3600):
        self.redis = redis_client
        self.ttl = ttl

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self.redis.hset(
            f"saga:{saga_id}",
            mapping={"name": saga_name, "status": "running", "started_at": now()},
        )
        await self.redis.expire(f"saga:{saga_id}", self.ttl)

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self.redis.hset(f"saga:{saga_id}", "status", "completed")
```

### Webhook (External Notification)

```python
import httpx


class WebhookListener(SagaListener):
    """Notify external systems via webhook."""

    def __init__(self, webhook_url: str, secret: str | None = None):
        self.url = webhook_url
        self.secret = secret

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        async with httpx.AsyncClient() as client:
            await client.post(
                self.url,
                json={"event": "saga_completed", "saga_name": saga_name, "saga_id": saga_id},
                headers={"X-Webhook-Secret": self.secret} if self.secret else {},
            )
```

## Keep sinks fast and independent

Sagaz logs and skips a listener that raises, so one failing sink stops neither the
others nor the saga. Catch errors in a listener only to handle them, for example with a
retry or a fallback.

Make listener methods async. The listener timeout can cancel an async call, but not a
synchronous one, and a synchronous call blocks the event loop while it runs:

```python
# Async: the listener timeout can cancel it
async def on_step_success(self, saga_name, step_name, ctx, result):
    await self.sink.write_async(...)

# Synchronous: blocks the event loop, and no timeout applies
def on_step_success(self, saga_name, step_name, ctx, result):
    self.sink.write_sync(...)
```

`SagaConfig.listener_timeout` cancels, logs and skips an async call after that many
seconds (default 5; `None` waits as long as it takes). Listeners run one after another,
so one hook can hold a step up for the timeout times the number of slow listeners.
`listener_dispatch="queued"` takes the calls off the steps' path.

```python
from sagaz import SagaConfig, configure

configure(SagaConfig(listener_timeout=1.0))
```

To measure each sink, wrap it in a listener that times the calls:

```python
class MonitoredListener(SagaListener):
    def __init__(self, inner: SagaListener, name: str):
        self.inner = inner
        self.name = name

    async def on_step_success(self, saga_name, step_name, ctx, result) -> None:
        start = time.monotonic()
        try:
            await self.inner.on_step_success(saga_name, step_name, ctx, result)
            listener_success.labels(listener=self.name).inc()
        except Exception:
            listener_errors.labels(listener=self.name).inc()
            raise
        finally:
            listener_duration.labels(listener=self.name).observe(time.monotonic() - start)
```

## Fan out through the broker instead

For sinks that must not touch the saga's process at all, publish the events once and
give each sink its own Kafka consumer group:

```
┌─────────────┐     ┌─────────────┐
│   Saga      │────▶│   Outbox    │────▶ Kafka Topic: saga-events
│  Executor   │     │  Listener   │
└─────────────┘     └─────────────┘              │
                                                 ├──────▶ Consumer Group: analytics
                                                 │              └──▶ Fluss
                                                 │
                                                 ├──────▶ Consumer Group: search
                                                 │              └──▶ Elasticsearch
                                                 │
                                                 └──────▶ Consumer Group: alerts
                                                                └──▶ PagerDuty
```

Each sink then scales on its own and can replay the topic. The events arrive later than
with listeners in the process.
