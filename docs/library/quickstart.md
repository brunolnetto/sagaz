# Quickstart Guide

In five minutes you write a saga, run it, watch it fail and keep its state in a database.

## 1. Install sagaz

```bash
pip install sagaz
```

## 2. Define a saga

A saga is a class. Each `@action` is a step, and the `@compensate` with the same name
undoes it:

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

## 3. Run it

Pass the saga its context. Each step's returned dict is merged into it:

```python
saga = OrderSaga()
result = await saga.run({
    "order_id": "ORD-123",
    "amount": 99.99
})

if "payment_id" in result:
    print(f"Order processed: {result['payment_id']}")
```

## 4. Handle a failure

A step that raises is retried, 3 times by default. When it still fails, sagaz compensates
the completed steps in reverse order. Then `run()` raises `SagaFailedError`:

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

[Retries, timeouts and deadlines](tour/retries-timeouts-deadlines.md) shows how to tune
the retries. The [errors reference](../reference/errors.md) lists every exception `run()`
can raise.

## 5. Keep the saga's state

Each run records its steps, context and outcome on the
[saga log](state/unified-saga-log.md). By default that log is in memory and is lost when
the process exits. To keep it, give the config a store:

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

To give every saga this config, call `configure(SagaConfig(saga_log=...))` once at
startup. A [`RecoveryWorker`](orchestration/step-statechart.md#recovery-worker) finishes a
run whose process died.

## 6. Publish events through an outbox {#with-transactional-outbox}

An `OutboxWorker` publishes the events stored in the outbox to a broker. It publishes at
least once: after a crash between publishing and marking the row sent, it publishes the
row again.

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

You run no DDL: `initialize()` creates the schema. Connect the broker yourself before you
start the worker.

## Next steps

| Topic | Link |
|-------|------|
| Learn the features one at a time | [Tour](tour/index.md) |
| Run a saga in a service | [Your first saga service](first-saga-service.md) |
| Pick the feature you need | [Which feature do I need?](index.md) |
| Storage, broker and observability settings | [Configuration](configuration.md) |
| Publish right after the commit | [Optimistic sending](messaging/optimistic-sending.md) |
| Write the outbox with the saga log | [Unified saga log](state/unified-saga-log.md) |
| The outbox worker's variables | [Configuration reference](../reference/configuration.md) |
| Mermaid diagrams of a saga | [Diagrams](diagrams.md) |
| Kubernetes deployment | [Kubernetes](../infrastructure/deployment/kubernetes.md) |
| The services each deployment needs | [Deployment topologies](../infrastructure/topologies.md) |
