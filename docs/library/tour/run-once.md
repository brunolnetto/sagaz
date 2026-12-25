# Running once

A customer double-clicks "pay". A client retries a request that had in fact succeeded.
Two protections keep an effect from happening twice.

```python title="run_once.py"
--8<-- "docs/library/tour/code/run_once.py"
```

It prints:

```text
--8<-- "docs/library/tour/code/run_once.out"
```

What to notice:

- **A saga id runs once.** Give `run()` a `saga_id` that identifies the business request
  (the checkout, the order): a second run with it is refused before any step runs.
- **A step key invokes the step at most once, across sagas.** `idempotency_key="charge-{order_id}"`
  is filled from the context. Another saga that reaches a completed key skips the step and
  gets the result the first one stored. A key whose step did not finish (a crash, a
  cancellation) stays held, in doubt: the step fails with `StepInDoubtError` until you
  check the effect and free the key.
- **Both need stores shared by your processes** to protect you in production: the saga
  id is checked in the saga log (`SagaConfig(saga_log=...)`), the step key in
  `SagaConfig.storage`. In this script the in-memory defaults are enough. See
  [Storage](storage.md).

## Next

- [Points of no return](pivots.md).
- [One effect, one run](../first-saga-service.md#one-effect-one-run): keys per tenant, a step in doubt, and freeing a key.
