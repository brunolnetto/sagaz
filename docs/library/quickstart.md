# Quickstart Guide

Get Sagaz running in 5 minutes.

## Installation

```bash
pip install sagaz
```

Or with extras:

```bash
pip install sagaz[postgres,rabbitmq]  # For production
pip install sagaz[postgres,kafka]     # With Kafka
```

## Basic Usage (Declarative API)

### 1. Define a Saga

```python
from sagaz import Saga, action, compensate

class OrderSaga(Saga):
    saga_name = "order-processing"
    
    @action("reserve_inventory")
    async def reserve_inventory(self, ctx):
        # Reserve items...
        return {"reservation_id": "RES-123"}
    
    @compensate("reserve_inventory")
    async def release_inventory(self, ctx):
        # Release reservation...
        pass
    
    @action("charge_payment", depends_on=["reserve_inventory"])
    async def charge_payment(self, ctx):
        # Charge customer...
        return {"payment_id": "PAY-456"}
    
    @compensate("charge_payment")
    async def refund_payment(self, ctx):
        # Refund payment...
        pass
```

### 2. Execute the Saga

```python
saga = OrderSaga()
result = await saga.run({
    "order_id": "ORD-123",
    "amount": 99.99
})

if "payment_id" in result:
    print(f"Order processed: {result['payment_id']}")
```

### 3. When a Saga Fails

A step that raises is retried (`max_retries`, default 3, with exponential backoff),
each attempt under its `timeout_seconds`. A `PermanentError`, or an error with
`retryable = False`, is not retried; `@action(retry=RetryPolicy(...))` sets a step's own
policy ([retries, timeouts and deadlines](tour/retries-timeouts-deadlines.md)). When the
step still fails, the completed steps are compensated in reverse order, and `run()`
raises one exception, `SagaFailedError`:

```python
from sagaz import SagaFailedError, SagaStatus

try:
    await OrderSaga().run({"order_id": "ORD-123", "amount": 99.99}, saga_id="ORD-123")
except SagaFailedError as e:
    e.failed_step          # "charge_payment"
    e.__cause__            # the step's own exception, e.g. CardDeclinedError
    if e.status == SagaStatus.FAILED:
        # A compensation failed too: these steps could not be undone.
        alert_on_call(e.saga_id, e.compensation_errors)   # {"reserve_inventory": error}
    # SagaStatus.ROLLED_BACK: everything was undone.
```

`run()` may also raise before any step runs (`SagaAlreadyExistsError`,
`SagaDefinitionError`, `SagaPersistenceError`, `ValueError`): the [errors
reference](../reference/errors.md) lists every exception and what it carries.

### 4. Keep the Saga's State

Each run records its steps, context and outcome on the
[saga log](state/unified-saga-log.md). Without `saga_log`, that log is in memory and is
lost when the process exits. To keep it, give the config a store:

```python
from sagaz import SagaConfig
from sagaz.core.storage.saga_log import create_saga_log_store

# sqlite://<path>, postgresql://... or redis://...
async with create_saga_log_store("sqlite://sagaz.db") as log:
    config = SagaConfig(saga_log=log)
    await OrderSaga(config=config).run({"order_id": "ORD-123", "amount": 99.99}, saga_id="ORD-123")
```

A saga id runs once: running `ORD-123` again raises `SagaAlreadyExistsError`. Look the
run up from the command line:

```bash
sagaz saga show ORD-123 --saga-log-url sqlite://sagaz.db
```

`configure(SagaConfig(saga_log=...))` sets the config of every saga. A run whose process
died is finished by a [`RecoveryWorker`](orchestration/step-statechart.md#recovery-worker).

---

## With Transactional Outbox

An `OutboxWorker` publishes the events stored in the outbox to the broker, at least once:
a crash after publishing and before marking the row sent publishes it again. The PostgreSQL outbox storage creates its schema when it is initialized;
there is no DDL to run.

```python
from sagaz.core.outbox import OutboxConfig, OutboxWorker, RabbitMQBroker
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage

storage = PostgreSQLOutboxStorage(
    connection_string="postgresql://user:pass@localhost/db"
)
broker = RabbitMQBroker(
    url="amqp://guest:guest@localhost/"
)

config = OutboxConfig(
    batch_size=100,
    poll_interval_seconds=1.0,
    max_retries=5,
)

await storage.initialize()  # Creates the outbox tables if they do not exist
await broker.connect()  # The worker does not connect the broker for you
worker = OutboxWorker(storage, broker, config)
await worker.start()  # Runs until stopped
```

See [optimistic sending](messaging/optimistic-sending.md) for publishing right after the
commit, the [unified saga log](state/unified-saga-log.md) for an outbox written with the
log, and the [configuration reference](../reference/configuration.md) for the worker's
variables.

---

## Next Steps

| Topic | Link |
|-------|------|
| Learn the features one at a time | [Tour](tour/index.md) |
| Run a saga in a service | [Your first saga service](first-saga-service.md) |
| Pick the feature you need | [Which feature do I need?](index.md) |
| Storage, broker and observability settings | [Configuration](configuration.md) |
| Step hooks and listeners | [Listeners](tour/listeners.md) |
| Mermaid diagrams of a saga | [Diagrams](diagrams.md) |
| Kubernetes deployment | [Kubernetes](../infrastructure/deployment/kubernetes.md) |
| The services each deployment needs | [Deployment topologies](../infrastructure/topologies.md) |
| Architecture | [Overview](../architecture/overview.md) |
