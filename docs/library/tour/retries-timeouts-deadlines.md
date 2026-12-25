# Retries, timeouts and deadlines

Networks fail for a moment and come back. You can try a step again before the saga gives
up, give each attempt a time limit, and give the whole saga a deadline.

```python title="retries.py"
--8<-- "docs/library/tour/code/retries.py"
```

It prints:

```text
--8<-- "docs/library/tour/code/retries.out"
```

What to notice:

- **`max_retries=3`** means up to four attempts. Between attempts sagaz waits a little
  longer each time: 10 ms, doubled after each attempt, never more than 30 seconds
  (`SagaConfig.retry_max_delay`).
- **`timeout_seconds`** limits one attempt. sagaz retries a timed-out attempt like a failed
  one.
- **`deadline=`** limits all the steps together. When it passes, the saga stops, undoes
  what it did and raises `SagaFailedError` caused by a `SagaTimeoutError`. The deadline
  does not cut the compensations short.
- **Compensations are retried too,** 3 times by default, with longer waits: 0.5, 1 and 2
  seconds. An outage of a second or two then leaves no effects for a person to undo.
  `@compensate(retry_backoff_base=, retry_max_delay=)` changes one compensation's waits;
  the [configuration reference](../../reference/configuration.md) lists the defaults.

## Errors not worth a retry

A declined card stays declined. Raise a `PermanentError`, or derive your error from it,
and the step fails at once. An error with `retryable = False` counts too. The saga then
compensates, or asks its forward recovery handler.

A service can also say when to come back. An error with a `retry_after` attribute, in
seconds, sets the next wait, within the cap and the attempt limit. A client sets it from a
429's `Retry-After` header.

A `RetryPolicy` groups these settings on one step:

```python
@action("charge", retry=RetryPolicy(max_retries=8, base=0.5, max_delay=30,
        permanent=(CardDeclined,), fast_retries=3, slow_interval=20))
```

This step is tried 3 times quickly, then every 20 seconds. [Retry policy](../../reference/retry-policy.md)
lists every field and its default. Each retry counts in
`sagaz_step_retries_total`, so a step that succeeds only on its last attempts shows before
it starts to fail.

Retried steps should be safe to repeat. If a step might have charged the card before it
failed, see [Running once](run-once.md).

## When the caller cancels

If the task awaiting `run()` is cancelled, the saga still compensates what completed. A
client that disconnects, a shutdown or an `asyncio.timeout` around `run()` all cancel it.
The saga stores its outcome, and only then raises `CancelledError`. A later cancellation
does not interrupt the compensations either. A cancelled `run()` can therefore take as
long as its compensations, within their own timeouts. Listeners get a `SagaFailedError`
caused by a `SagaCancelledError`.

## Next

- [Running once](run-once.md).
- [Configuration](../configuration.md): defaults for every saga (`default_max_retries`, `default_timeout`).
- [Errors reference](../../reference/errors.md): `PermanentError`, `SagaTimeoutError` and
  `SagaCancelledError`.
