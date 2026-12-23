# Configuration Guide

Sagaz provides a unified configuration system through `SagaConfig` that centralizes 
settings for storage, message brokers, and observability.

## Quick Start

```python
from sagaz import SagaConfig, Saga, configure, action

# Create configuration
config = SagaConfig(
    storage=PostgreSQLSagaStorage("postgresql://localhost/db"),
    broker=KafkaBroker(bootstrap_servers="localhost:9092"),
    metrics=True,
    tracing=True,
    logging=True,
)

# Apply globally
configure(config)

# All sagas automatically inherit this config
class OrderSaga(Saga):
    saga_name = "order-processing"
    
    @action("create_order")
    async def create_order(self, ctx):
        return {"order_id": "ORD-123"}
```

---

## Configuration Options

Every `SagaConfig` option, its type and default is listed in the
[configuration reference](../reference/configuration.md#sagaconfig-options).

### Parallel failure strategies

When one of several steps running at the same time fails, `failure_strategy` decides what
happens to the others before the saga compensates (`WAIT_ALL`, `FAIL_FAST` or
`FAIL_FAST_WITH_GRACE`, the default):

```python
configure(SagaConfig(failure_strategy="WAIT_ALL"))
```

See [parallel failure strategies](../reference/configuration.md#parallel-failure-strategies)
for what each strategy does, and why a cancelled step is not compensated.

---

## Storage Backends

### PostgreSQL (Recommended for Production)

```python
from sagaz.core.storage import PostgreSQLSagaStorage

config = SagaConfig(
    storage=PostgreSQLSagaStorage("postgresql://user:pass@localhost/db")
)
```

### Redis

```python
from sagaz.core.storage import RedisSagaStorage

config = SagaConfig(
    storage=RedisSagaStorage("redis://localhost:6379/0")
)
```

### In-Memory (Testing Only)

```python
from sagaz.core.storage import InMemorySagaStorage

config = SagaConfig(
    storage=InMemorySagaStorage()  # This is the default
)
```

---

## Message Brokers

### Kafka

```python
from sagaz.core.outbox import KafkaBroker

config = SagaConfig(
    storage=storage,
    broker=KafkaBroker(bootstrap_servers="localhost:9092"),
)
```

### RabbitMQ

```python
from sagaz.core.outbox import RabbitMQBroker

config = SagaConfig(
    storage=storage,
    broker=RabbitMQBroker(url="amqp://guest:guest@localhost/"),
)
```

### Redis Streams

```python
from sagaz.core.outbox.brokers.redis import RedisBroker, RedisBrokerConfig

config = SagaConfig(
    storage=storage,
    broker=RedisBroker(RedisBrokerConfig(url="redis://localhost:6379/0")),
)
```

For TLS, set `ssl=True` (or use a `rediss://` URL); `ssl_cert_reqs` (`required`, the
default, `optional` or `none`) says whether the server certificate is verified.

---

## Outbox Storage Derivation

When you set a `broker` but don't explicitly set `outbox_storage`, Sagaz will 
automatically derive the outbox storage from your saga storage:

```python
# Saga storage is PostgreSQL
config = SagaConfig(
    storage=PostgreSQLSagaStorage("postgresql://localhost/db"),
    broker=KafkaBroker(...),
    # outbox_storage auto-derived as PostgreSQLOutboxStorage on the same database
)
```

### Why This Matters

Deriving the outbox storage from a PostgreSQL saga storage puts the outbox table in the
**same database** as the saga state, so queued events survive restarts. It does **not**
make them atomic with the saga's state: the derived `PostgreSQLOutboxStorage` opens its own
connection pool, and in the classic layout `OutboxSagaListener` inserts the event after the
state write, so a crash between the two loses the event. To queue lifecycle events in the
same transaction as the transition, use the unified layout with a `Publication`; see
[the unified saga log](state/unified-saga-log.md) and
[execution guarantees](../reference/execution-guarantees.md#what-commits-atomically).

### Warnings

If you use in-memory or Redis saga storage with a broker, you'll see a warning:

```
WARNING - Broker configured without explicit outbox_storage. 
Using InMemoryOutboxStorage - events will NOT survive restarts. 
For production, set outbox_storage explicitly.
```

---

## Environment Variables

For 12-factor applications, use `SagaConfig.from_env()`:

```python
config = SagaConfig.from_env()
configure(config)
```

The variables it reads, and the URL schemes of `SAGAZ_STORAGE_URL` and `SAGAZ_BROKER_URL`,
are listed in the [configuration reference](../reference/configuration.md#sagaconfig-environment-variables).

---

## Immutable Updates

`SagaConfig` supports immutable updates for runtime changes:

```python
# Create a new config with different storage
new_config = config.with_storage(new_storage)

# Create a new config with different broker
new_config = config.with_broker(new_broker, outbox_storage=new_outbox)
```

---

## Per-Saga Configuration

You can override global config for specific sagas:

```python
# Global config
configure(SagaConfig(metrics=True, logging=True))

# This saga uses a different config
special_config = SagaConfig(metrics=False, logging=True)

saga = SpecialSaga(config=special_config)
```

---

## Custom Listeners

You can pass custom listener instances instead of booleans:

```python
from sagaz import LoggingSagaListener, MetricsSagaListener

config = SagaConfig(
    logging=LoggingSagaListener(level=logging.DEBUG),
    metrics=MetricsSagaListener(prefix="my_app_"),
    tracing=False,
)
```

Listeners run on the hot path: each step waits for them. A listener that raises is
logged and ignored, and an async listener call that takes longer than
`listener_timeout` seconds (default 5) is cancelled, logged and skipped, so a slow
listener cannot hold up the saga. Keep listeners quick and hand slow work (an HTTP
call, a write to another system) to a queue of your own. `listener_timeout=None` waits
as long as each call takes. A synchronous listener cannot be interrupted.
Choreography applies the same bound (`ChoreographyEngine(listener_timeout=...)`).

`SagaConfig(listener_dispatch="queued")` takes listener calls off the steps' path
(#851): each call is queued, with its arguments taken then, and one worker makes them in
order, so a slow listener does not delay a step. When more than `listener_queue_size`
calls are pending (default 1000), a step waits for room instead of losing one.
`await drain_listeners(config)` (from `sagaz.core.listeners`) waits until they are made;
`drain_listeners(config, stop=True)` gives them `listener_drain_timeout` seconds (default
10), then logs and counts what it discards. A `ChoreographyEngine(listener_dispatch=
"queued")` does the same for participants' step and compensation hooks, and drains in
`stop()`, as the tracker's `listener_dispatch` does since 2.8.0. Inline stays the default.

---

## Configuration Hierarchy

An explicit `config=`, a class-level `listeners` attribute, the global `configure()` and
the defaults apply in that order: see the
[configuration hierarchy](../reference/configuration.md#configuration-hierarchy).
