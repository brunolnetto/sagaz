# Errors

The exceptions a saga run can raise, and where each one comes from. All of them can be
imported from `sagaz`; the saga exceptions derive from `SagaError`.

A step that raises is retried (`max_retries`, default 3, with exponential backoff),
each attempt under its `timeout_seconds`, unless the error is permanent
([Retries, timeouts and deadlines](../library/tour/retries-timeouts-deadlines.md)). When it
still fails, the completed steps are compensated in reverse order, and `run()` raises one
exception, `SagaFailedError`. The step's own exception is its `__cause__`.

| Exception | Raised | What it carries |
|---|---|---|
| `SagaFailedError` | By `run()` when the run failed: the one exception a failed run raises. The step's (or storage's) exception is `__cause__` | `saga_id`, `saga_name`, `failed_step` (or `None`, e.g. the state could not be saved), `compensation_errors` (step name → the exception its compensation raised), `status`: `ROLLED_BACK` (everything was undone), `PARTIALLY_COMMITTED` (undone up to a pivot that stays done), `FORWARD_RECOVERY` (stopped after a pivot, waiting for a person) or `FAILED` (a compensation failed too: these steps could not be undone) |
| `SagaAlreadyExistsError` | By `run()` before any step runs: the `saga_id` already ran (or is running), so the same order is not charged twice. Pass `allow_rerun=True` to run it again on purpose | `saga_id`, `status` |
| `SagaDefinitionError` | The definition cannot be right, and it is raised when the saga is created or the step added, before any step runs. Cases: a `depends_on` that names no step, or a single string instead of a list; a dependency cycle; a `@compensate` or `@forward_recovery` of a missing step; two steps with one name; an empty step name; a step function that is not callable; a negative timeout or retry count; an invalid `deadline` or `retry_backoff_base` class attribute. Also a `ValueError` | |
| `SagaPersistenceError` | The saga's state could not be recorded on its saga log. Set `SagaConfig(tolerate_persistence_errors=True)` to only log it | `saga_id`, `phase` |
| `SagaTimeoutError` | A step's timeout, or the saga's deadline, ran out. It is the `__cause__` of the `SagaFailedError`. Also a `TimeoutError` | |
| `SagaCancelledError` | The task awaiting `run()` was cancelled. The saga compensates what completed, then the caller gets `asyncio.CancelledError`; listeners get a `SagaFailedError` whose `__cause__` is this | |
| `PermanentError` | Not raised by sagaz: raise it, or derive your error from it, in a step that retrying cannot fix. The step is not retried. It is the `__cause__` of the `SagaFailedError` | |
| `StepInDoubtError` | A step's `idempotency_key` is held by a run that did not finish the step, so the step fails without running. It is the `__cause__` of the `SagaFailedError`. Check the effect, then free the key with `sagaz.release_step_key()`: see [one effect, one run](../library/first-saga-service.md#one-effect-one-run) | `key`, `step_name`, `held_by` (the saga id holding the key) |
| `MissingDependencyError` | A backend needs an optional package that is not installed (for example `redis` or `asyncpg`) | `package` |
| `ValueError` | By `run()` for a `saga_id` that is not a non-empty string | |

A step returns a dict, which is merged into the context, or `None`. Any other value, or
a dict that replaces the run's `saga_id` or `tenant_id`, fails the step with a
`SagaDefinitionError`: the step ran, so it is compensated with the others.

Invalid configuration values raise `ValueError` or `TypeError` when the configuration is
built: see [SagaConfig and validation](configuration.md#sagaconfig-and-validation).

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
