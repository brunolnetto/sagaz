# Multi-Sink Fan-out Pattern

## Overview

The Multi-Sink Fan-out pattern routes saga events to several destinations. It is **natively supported** in Sagaz through several `SagaListener`s on one saga. Sagaz calls them **one after another**, in list order, for each hook (`sagaz/core/listeners/_notify.py`): a slow sink delays the sinks after it and the saga step that triggered the hook.

## Architecture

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

## Implementation

### Registering Multiple Listeners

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

`SagaConfig(extra_listeners=[...])` adds listeners to every saga instead. `OutboxSagaListener`
inserts the event after the saga's state is saved, so a crash in between loses it; for
events queued in the same transaction as the saga's state, use a `Publication` on the
[unified saga log](../state/unified-saga-log.md).

### Custom Sink Listener Template

Override only the hooks you need; their names and arguments are those of `SagaListener`
(`sagaz/core/listeners/_base.py`):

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

## Common Sink Implementations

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

## Best Practices

### 1. Listener Independence

Each listener should be independent and not depend on others. Sagaz already logs and
skips a listener that raises, so one failing sink does not stop the others or the saga.
Catch errors yourself only to handle them (a retry, a fallback):

```python
# ✅ Good - each listener handles its own errors
class ResilientListener(SagaListener):
    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        try:
            await self._write_to_sink(...)
        except Exception as e:
            logger.error(f"Listener failed: {e}")
```

### 2. Async All the Way

Listeners run one after another, not in parallel. Make their methods async anyway: an
async call can be cut off by the listener timeout, a synchronous one cannot, and it
blocks the event loop while it runs:

```python
# ✅ Good - async: the listener timeout can cancel it
async def on_step_success(self, saga_name, step_name, ctx, result):
    await self.sink.write_async(...)

# ❌ Bad - blocks the event loop, and no timeout applies
def on_step_success(self, saga_name, step_name, ctx, result):
    self.sink.write_sync(...)  # Blocks!
```

### 3. Configure Timeouts

Each async listener call is cancelled, logged and skipped after
`SagaConfig.listener_timeout` seconds (5 by default; `None` waits as long as it takes).
Because listeners run one after another, a hook can hold up a step for up to the timeout
times the number of slow listeners:

```python
from sagaz import SagaConfig, configure

configure(SagaConfig(listener_timeout=1.0))
```

### 4. Monitor Listener Health

Track listener performance:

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
            duration = time.monotonic() - start
            listener_duration.labels(listener=self.name).observe(duration)
```

## Alternative: Kafka Consumer Groups

For more decoupled fan-out, use multiple Kafka consumer groups:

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

This approach:
- Decouples sinks from saga execution
- Enables independent scaling
- Provides replay capability
- Adds latency vs in-process listeners

## Related Documentation

- SagaListener API
- [Fluss Analytics](https://github.com/brunolnetto/sagaz/blob/develop/project/archive/future/fluss-analytics.md)
- [Dead Letter Queue](dead-letter-queue.md)
