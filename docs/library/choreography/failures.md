# Retries and compensation

This guide shows how to retry a failed handler and how a choreography undoes a
transaction when a handler still fails. The defaults and every option are in
[Choreography options](../../reference/choreography-options.md#handler-options).

## Set retries and timeouts

A handler that raises is retried, as an orchestrated step is. By default it runs up to
4 times: 3 retries, each attempt limited to 60 seconds. The waits between attempts grow
exponentially, up to 30 seconds. A compensation's waits start at 0.5 seconds, so its
retries outlast a short outage.

Set them per handler, or for every handler of an engine:

```python
@on_event("inventory.reserved", max_retries=5, timeout_seconds=10)
async def charge(self, event: Event) -> None: ...

participant.on("inventory.reserved", charge, max_retries=5, timeout_seconds=10)
engine = ChoreographyEngine(bus, default_max_retries=3, default_timeout=60.0)
```

A retried handler runs again, so make one with an external effect idempotent, such as a
card charge with an idempotency key. Otherwise give it `max_retries=0`.

Compensations are retried the same way. `@compensate(..., max_retries=,
timeout_seconds=, retry_backoff_base=, retry_max_delay=)` overrides the engine's
defaults.

## Use a retry policy

A handler takes the [`RetryPolicy`](../tour/retries-timeouts-deadlines.md) of
orchestrated steps. A policy can name errors that are never retried, honour an error's
own wait, and slow down after a few fast retries:

```python
@on_event("inventory.reserved", retry=RetryPolicy(max_retries=5, permanent=(CardDeclined,)))
async def charge(self, event: Event) -> None: ...

participant.on("inventory.reserved", charge, retry=RetryPolicy(max_retries=5))
```

[Retry policy](../../reference/choreography-options.md#retry-policy) lists how each
error is treated and which settings take precedence.

## Undo a handler that failed after its effect

By default a handler that raised is not compensated, because its action never
completed. Some handlers raise after their effect: a handler charges the card, then
times out. Use `@compensate(..., when="started")` to undo such a handler too. Without a
subclass, write `on(..., compensation_when="started")`. It works as the orchestrated
[`@compensate(when="started")`](../first-saga-service.md#undo-a-step-that-failed-after-its-effect) does.

This compensation must cope with an action that may not have happened. For instance, it
refunds only a charge that it finds.

## What happens when a handler still fails

When a handler still raises after its retries, its engine publishes
`choreography.compensate`. The event names the failing participant, the event it was
handling and the reason. Then:

1. Every participant receives the request.
2. Each one runs its `@compensate` methods for the actions it completed in that
   transaction, newest first.
3. Each one reports with `choreography.compensated`.

The failed action itself is not compensated, because it never completed. An action
counts as completed once its handler emits its result, or returns.

You can still model a failure as a domain event, for example a `payment.failed` that
other participants handle with `@on_event`. The engine adds the generic path for
unexpected errors.

## Events after the end of a transaction

A participant does not act on a transaction that has ended for it:

- **After a compensation**, it ignores that transaction's business events. They are
  counted with `outcome="after_compensation"` and logged, but their handlers do not run.
  [Compensation is commutative](../../concepts/orchestration-and-choreography.md#compensation-is-commutative)
  explains why.
- **After a completion event**, it ignores later business events of the transaction,
  because no compensation will come to undo them. They are counted with
  `outcome="after_completion"` and logged with their event time and recording time.
  A `choreography.compensate` that arrives after a completion still runs, and undoes
  nothing: the participant forgot its actions when the transaction completed.

`ChoreographyEngine(act_after_completion=True)` runs handlers after a completion
instead. [Late events](../../reference/time-axes.md#late-events) has the full rules,
including duplicates and how long a participant remembers an ended transaction.

## A handler still running when its transaction is compensated

A handler can still run when `choreography.compensate` arrives. For example, it awaits a
payment provider while a deadline expires, or another branch fails. Its participant has
recorded nothing for it yet. So the compensation has nothing of it to undo, and the
participant ends its part of the transaction.

When the handler then completes, the transaction has already ended, so its action is
not recorded. The participant undoes that action at once:

1. It runs the action's `@compensate` method, with its retries and timeout. Where the
   method sets none, the engine's defaults apply.
2. The method runs in a span, and the listeners' `on_compensation_*` hooks see it.
3. The participant publishes a second `choreography.compensated` report for the
   transaction, with `"late": true`. The report lists the action in `undone`, or in
   `failed` if the compensation still raised.

The tracker adds the second report to the first one. A transaction that ended
`rolled_back` stays `rolled_back`, and becomes `failed` if the late compensation fails.
`sagaz_choreography_compensations_total` counts it with `outcome="undone_late"` or
`"failed_late"`.

What else holds:

- **Once per action.** The participant state decides whether the action came too late
  in the same write that would record it. An action is never undone twice: not when the
  compensation already undid it, not when a handler emits twice, not on a redelivery.
  On the saga log, the write's guard drops the action, and the late undo is claimed once
  in `saga_delivery`.
- **The handler's events are still published.** The other participants ignore them,
  because they compensated too.
- **A pivot is kept.** A [pivot](pivots.md) handler that completes after its
  participant compensated keeps its effect. The participant logs an error, counts it
  with `outcome="kept_late"` and lists the action in `kept` in its late report. Its
  `choreography.pivoted` notice makes the tracker report the transaction
  `partially_committed`.
- **It is not a late event.** [Late-event rules](deadlines.md#what-happens-to-a-late-event)
  judge an event before its handler runs. A handler that is already running is not
  judged again when it completes.
