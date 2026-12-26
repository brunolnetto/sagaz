# Retry policy

How an orchestrated step is retried: `@action(..., retry=RetryPolicy(...))`, from
`sagaz.core.retry`. A choreography handler takes the same policy; its defaults are in
[Choreography options](choreography-options.md#retry-policy). The
[tour](../library/tour/retries-timeouts-deadlines.md) shows it in use.

## Fields

Every field is optional. A field left `None` takes the step's or the saga's setting.

| Field | Type | When `None` | Meaning |
|---|---|---|---|
| `max_retries` | `int` ≥ 0 | the step's `max_retries`, else `SagaConfig.default_max_retries` (3) | Retries after the first attempt fails. A step runs at most `max_retries + 1` times. |
| `base` | `float` ≥ 0 | `Saga.retry_backoff_base` (0.01 s) | The first backoff wait, in seconds, doubled after each retry. |
| `max_delay` | `float` ≥ 0 | `SagaConfig.retry_max_delay`, else 30 s | The longest wait, whatever asks for it. |
| `permanent` | tuple of exception types | `()` | Errors that are never retried. |
| `fast_retries` | `int` ≥ 0 | no slow phase | Retries at the backoff's pace before the slow phase. |
| `slow_interval` | `float` ≥ 0 | no slow phase | The wait between the slow phase's retries, in seconds. |

`fast_retries` and `slow_interval` go together: setting only one raises
`SagaDefinitionError`, and so does a negative number or a non-exception in `permanent`.

## The wait before each retry

The first rule that applies sets the wait:

1. **The error's own delay.** An error with a numeric `retry_after` attribute, in
   seconds, sets the next wait. A client sets it from a 429's `Retry-After` header. It
   applies to that wait only, never above `max_delay`, and the retry limit still holds.
2. **The slow phase.** After `fast_retries` retries, each wait is `slow_interval`
   seconds, never above `max_delay`.
3. **Exponential backoff.** `base * 2**n` seconds for retry `n` (0 for the first),
   never above `max_delay`.

## Errors that are not retried

A permanent error fails the step at once. The saga then compensates, or asks the step's
forward recovery handler. An error is permanent when:

- it is a `PermanentError` (`sagaz.core.retry`), or derives from it;
- its class is in the policy's `permanent`;
- it has `retryable = False`.

A step without a policy uses an empty one, so permanent errors and `retry_after` still
count.

## Metric

Each retry counts in `sagaz_step_retries_total{saga_name, step_name}`
([Metrics](metrics.md)).
