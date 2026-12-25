# Listeners

You want a log line for every step, a metric for every failure, an audit trail. A
listener receives what happens in a saga, so the steps stay about the business.

```python title="listeners.py"
--8<-- "docs/library/tour/code/listeners.py"
```

It prints:

```text
--8<-- "docs/library/tour/code/listeners.out"
```

What to notice:

- **Override only the hooks you need.** There is one for the saga starting, completing
  and failing, and one for each step and each compensation.
- **A listener cannot break a saga.** One that raises is logged and skipped; a slow
  async one is cancelled after 5 seconds (`SagaConfig(listener_timeout=)`). A synchronous
  listener cannot be interrupted, so the saga waits for it, unless
  `SagaConfig(listener_dispatch="queued")` takes the calls off the steps' path (see
  [custom listeners](../configuration.md#custom-listeners)).
- **sagaz ships listeners** for logging (`LoggingSagaListener`), Prometheus metrics
  (`MetricsSagaListener`), tracing (`TracingSagaListener`) and the transactional outbox
  (`OutboxSagaListener`).

## Step hooks

A listener sees every saga. To act on one step only, give that step callbacks:

```python
from sagaz import Saga, action, compensate

async def log_step_start(ctx, step_name):
    print(f"Starting step: {step_name}")

async def publish_order_created(ctx, step_name, result):
    await event_bus.publish("order.created", result)

async def alert_on_failure(ctx, step_name, error):
    await pagerduty.alert(f"Step {step_name} failed: {error}")

class OrderSaga(Saga):
    @action(
        "create_order",
        on_enter=log_step_start,
        on_success=publish_order_created,
        on_failure=alert_on_failure,
    )
    async def create_order(self, ctx):
        return {"order_id": "ORD-123"}
```

### Available hooks

| Hook | Signature | When Called |
|------|-----------|-------------|
| `on_enter` | `(ctx, step_name)` | Before step executes |
| `on_success` | `(ctx, step_name, result)` | After successful completion |
| `on_failure` | `(ctx, step_name, error)` | When step raises exception |
| `on_compensate` | `(ctx, step_name)` | When compensation runs (an argument of `@compensate`) |
| `on_exit` | `(ctx, step_name)` | After the step, whether it succeeded or failed |

## Next

- [Storage](storage.md).
- [Metrics reference](../../reference/metrics.md): every metric; [Observability](../../operations/observability.md) and [Tracing](../../operations/tracing.md): collecting metrics, logs and spans.
- [Alerting](../../operations/alerting.md): ready-made Prometheus alert rules.
