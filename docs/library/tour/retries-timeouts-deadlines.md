# Retries, timeouts and deadlines

Networks fail for a moment and come back. A step can be tried again before the saga
gives up, each attempt can have a time limit, and the saga as a whole can have a deadline.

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
- **Compensations wait longer.** A compensation that fails is retried too (3 times by
  default), waiting 0.5, 1 and 2 seconds, so an outage of a second or two does not leave
  effects for a person to undo. `@compensate(retry_backoff_base=, retry_max_delay=)` or
  `SagaConfig.compensation_backoff_base` and `compensation_max_delay` change it. A saga
  whose compensations keep failing takes longer to end `failed` than it did before 2.9.
- **`timeout_seconds`** limits one attempt. A timed-out attempt is retried like a failed one.
- **`deadline=`** limits all the steps together. When it passes, the saga stops, undoes
  what it did and raises `SagaFailedError` caused by a `SagaTimeoutError`. The
  compensations are not cut short by the deadline.
- **Cancelling `run()` undoes too.** If the task awaiting `run()` is cancelled (a client
  that disconnects, a shutdown, an `asyncio.timeout` around it), the saga compensates
  what completed, stores its outcome, and only then raises `CancelledError`. A
  cancellation, the first or a later one, does not interrupt the compensations, so a
  cancelled `run()` may take as long as they do, within their own timeouts. Listeners
  get `SagaFailedError` caused by `SagaCancelledError`.
- **Not every error is worth a retry.** A declined card stays declined. Raise a
  `PermanentError` (or derive your error from it), or list the types on the step, and
  the step fails at once: the saga compensates, or asks its forward recovery handler.
  An error with `retryable = False` counts too.
- **The service can say when to come back.** An error with a `retry_after` attribute
  (seconds), as a client sets from a 429's `Retry-After` header, sets the next wait,
  within the cap and the attempt limit.
- **A policy groups these.** `@action("charge", retry=RetryPolicy(max_retries=8,
  base=0.5, max_delay=30, permanent=(CardDeclined,), fast_retries=3,
  slow_interval=20))` tries 3 times quickly, then every 20 seconds. Each retry counts in
  `sagaz_step_retries_total`, so a step that succeeds only on its last attempts shows
  before it starts to fail.
- **Retried steps should be safe to repeat.** If a step might have charged the card
  before failing, see [Running once](run-once.md).

## Next

- [Running once](run-once.md).
- [Configuration](../configuration.md): defaults for every saga (`default_max_retries`, `default_timeout`).
