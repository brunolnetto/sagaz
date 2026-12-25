# Configuration

This guide shows how to set up `SagaConfig`: where sagas record their state, which
storage and broker they use, and which listeners run. Every option, its type and its
default is in the [configuration reference](../reference/configuration.md#sagaconfig-options).

## Configure every saga at once

Build a `SagaConfig` and pass it to `configure()`. Every saga then uses it:

```python
from sagaz import SagaConfig, Saga, configure, action

config = SagaConfig(
    saga_log="postgresql://localhost/db",
    storage=PostgreSQLSagaStorage("postgresql://localhost/db"),
    broker=KafkaBroker(bootstrap_servers="localhost:9092"),
    metrics=True,
    tracing=True,
    logging=True,
)
configure(config)


class OrderSaga(Saga):  # uses config
    saga_name = "order-processing"

    @action("create_order")
    async def create_order(self, ctx):
        return {"order_id": "ORD-123"}
```

`saga_log` is where each saga's state, events and outbox are recorded. Without it, sagas
record on an in-memory log that is lost when the process exits. The
[unified saga log](state/unified-saga-log.md) guide explains the choices.

## Choose the storage

`storage` keeps everything that is not a saga's state: run leases, trigger slots, step
idempotency keys, tenants, webhook status, manifests and versions.

PostgreSQL is the choice for production:

```python
from sagaz.core.storage import PostgreSQLSagaStorage

config = SagaConfig(storage=PostgreSQLSagaStorage("postgresql://user:pass@localhost/db"))
```

Redis works too:

```python
from sagaz.core.storage import RedisSagaStorage

config = SagaConfig(storage=RedisSagaStorage("redis://localhost:6379/0"))
```

The default is in memory, for tests:

```python
from sagaz.core.storage import InMemorySagaStorage

config = SagaConfig(storage=InMemorySagaStorage())
```

## Choose a broker

Set `broker` to publish the outbox's events. Kafka:

```python
from sagaz.core.outbox import KafkaBroker

config = SagaConfig(storage=storage, broker=KafkaBroker(bootstrap_servers="localhost:9092"))
```

RabbitMQ:

```python
from sagaz.core.outbox import RabbitMQBroker

config = SagaConfig(storage=storage, broker=RabbitMQBroker(url="amqp://guest:guest@localhost/"))
```

Redis Streams:

```python
from sagaz.core.outbox.brokers.redis import RedisBroker, RedisBrokerConfig

config = SagaConfig(
    storage=storage,
    broker=RedisBroker(RedisBrokerConfig(url="redis://localhost:6379/0")),
)
```

For Redis over TLS, set `ssl=True` or use a `rediss://` URL. `ssl_cert_reqs` says
whether the server certificate is verified: `required` (the default), `optional` or
`none`.

### Where the outbox is kept

When you set `broker` without `outbox_storage`, Sagaz derives the outbox storage from
`storage`. A PostgreSQL storage gives a `PostgreSQLOutboxStorage` on the same database:

```python
config = SagaConfig(
    storage=PostgreSQLSagaStorage("postgresql://localhost/db"),
    broker=KafkaBroker(...),
    # outbox_storage: PostgreSQLOutboxStorage on the same database
)
```

The queued events then survive restarts. They are not atomic with the saga's state,
though. The derived storage opens its own connection pool, and the outbox listener
inserts each event after the state is recorded. A crash between the two loses the event.
To queue events in the same transaction as the state, set `publish=` to a `Publication`:
see [the unified saga log](state/unified-saga-log.md) and
[what commits atomically](../reference/execution-guarantees.md#what-commits-atomically).

An in-memory or Redis storage gives an in-memory outbox, and Sagaz warns:

```
WARNING - Broker configured without explicit outbox_storage.
Using InMemoryOutboxStorage - events will NOT survive restarts.
For production, set outbox_storage explicitly.
```

## Run the other steps of a parallel level {#parallel-failure-strategies}

`failure_strategy` decides what happens to steps still running when a parallel step
fails, before the saga compensates. The choices are `WAIT_ALL`, `FAIL_FAST` and
`FAIL_FAST_WITH_GRACE` (the default):

```python
configure(SagaConfig(failure_strategy="WAIT_ALL"))
```

[Parallel failure strategies](../reference/configuration.md#parallel-failure-strategies)
says what each one does, and why a cancelled step is not compensated.

## Read the configuration from the environment

`SagaConfig.from_env()` builds the configuration from environment variables:

```python
config = SagaConfig.from_env()
configure(config)
```

The reference lists [the variables it reads](../reference/configuration.md#sagaconfig-environment-variables)
and the URL schemes of `SAGAZ_STORAGE_URL` and `SAGAZ_BROKER_URL`.

## Change a configuration

`SagaConfig` is immutable. `with_storage()` and `with_broker()` return a new one:

```python
new_config = config.with_storage(new_storage)
new_config = config.with_broker(new_broker, outbox_storage=new_outbox)
```

## Give one saga its own configuration

Pass `config=` to override the global configuration for one saga:

```python
configure(SagaConfig(metrics=True, logging=True))

special_config = SagaConfig(metrics=False, logging=True)
saga = SpecialSaga(config=special_config)
```

An explicit `config=` wins over a class's `listeners` attribute, which wins over
`configure()`, which wins over the defaults. See the
[configuration hierarchy](../reference/configuration.md#configuration-hierarchy).

## Use your own listeners {#custom-listeners}

Pass listener instances instead of booleans:

```python
from sagaz import LoggingSagaListener, MetricsSagaListener

config = SagaConfig(
    logging=LoggingSagaListener(level=logging.DEBUG),
    metrics=MetricsSagaListener(),
    tracing=False,
)
```

Listeners run on the steps' path: each step waits for them. Keep them quick, and hand
slow work such as an HTTP call to a queue of your own. Sagaz protects the saga from a
listener that misbehaves:

- A listener that raises is logged and ignored.
- An async listener call that takes longer than `listener_timeout` seconds (default 5)
  is cancelled, logged and skipped. `listener_timeout=None` waits as long as it takes.
- A synchronous listener cannot be interrupted.

`ChoreographyEngine(listener_timeout=...)` applies the same bound to choreography.

### Take listeners off the steps' path

`SagaConfig(listener_dispatch="queued")` queues each listener call with its arguments.
One worker makes the calls in order, so a slow listener does not delay a step:

- When more than `listener_queue_size` calls are pending (default 1000), a step waits
  for room. No call is lost.
- `await drain_listeners(config)` (from `sagaz.core.listeners`) waits until every call
  is made.
- `drain_listeners(config, stop=True)` waits `listener_drain_timeout` seconds
  (default 10), then logs and counts the calls it discards.

`ChoreographyEngine(listener_dispatch="queued")` does the same for participants' step
and compensation hooks, and drains in `stop()`. So does the tracker's
`listener_dispatch`. Inline dispatch is the default.
