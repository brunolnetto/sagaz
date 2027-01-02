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
- **A listener cannot break a saga.** One that raises is logged and skipped. A slow
  async one is cancelled after 5 seconds (`SagaConfig(listener_timeout=)`). The saga
  waits for a synchronous listener, which cannot be interrupted;
  [custom listeners](../configuration.md#custom-listeners) shows how to take the calls
  off the steps' path.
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
| `on_exit` | `(ctx, step_name)` | After the step, whether it succeeded, failed or was cancelled |

### Changing the context from a hook

A hook gets a copy of the context. To change the context, return the changes as a dict;
they are merged into the context, and the saga log records them:

```python
def remember_charge(ctx, step_name, result):
    return {"charged_at": result["charged_at"]}
```

A hook that returns nothing changes nothing. Its error is logged and does not fail the
saga.

!!! warning "Changing the context in place is deprecated"
    A hook that changes its `ctx` in place (`ctx["key"] = value`) still works: the keys it
    adds or changes are merged into the context when it returns. It raises a
    `DeprecationWarning`, and it stops working in 4.0. Return the changes instead.

Steps and compensations run on a copy too. What a step returns is merged into the context,
as before; what it changes in its `ctx` in place is merged too, when it returns or raises.
A key deleted from the copy stays in the context. Values other than dicts, lists, sets and
tuples are shared with the copy, so a change inside such an object (an attribute of a
dataclass) still reaches the object itself.

Steps of one level that run in parallel each get their own copy: one no longer sees what
another changes in place until that step has returned.

## Next

- [Storage](storage.md).
- [Metrics reference](../../reference/metrics.md): every metric; [Observability](../../operations/observability.md) and [Tracing](../../operations/tracing.md): collecting metrics, logs and spans.
- [Alerting](../../operations/alerting.md): ready-made Prometheus alert rules.
