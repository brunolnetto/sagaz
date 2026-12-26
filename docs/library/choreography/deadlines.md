# Deadlines and late events

This guide shows how to compensate a transaction that takes too long, and how to judge
its events by when they happened. In orchestration, the coordinator times out a step.
In a choreography nobody owns time unless you give it an owner.
[Time axes](../../reference/time-axes.md) defines the clocks and the exact rules.

## Give a transaction a deadline

Give the deadline to the participant that starts the transaction:

```python
await orders.begin("order.created", data, deadline=30)   # seconds, or a timedelta
```

That participant owns the deadline. If no completion event arrives in time, its engine
publishes `choreography.compensate` with `reason="deadline exceeded"`. Every participant
then undoes its part. A completion or a compensation clears the deadline. Events that
arrive after the compensation are not acted on.

How the engine watches deadlines:

- It checks them every `deadline_poll_interval` seconds, 1 by default.
- With a durable state, deadlines survive restarts, and replicas share them. With the
  in-memory state, a restart loses them.
- A replica claims an expired deadline for `deadline_lease` seconds, 60 by default,
  before it publishes. So one replica compensates. If it dies before the compensation is
  handled, another replica publishes again after the lease. A second
  `choreography.compensate` is harmless: participants have nothing left to undo.

While a participant waits in [forward recovery](pivots.md#recover-forward-after-a-pivot),
the deadline is suspended. It cannot expire, whichever process checks it, restarts
included. Once every stop is resumed, the deadline goes on with the time that was left
at the stop. A resolution ends it.

## Measure the deadline in event time

By default a deadline is measured in **processing time**: on the owner's clock, from
when it recorded the transaction. A participant can measure it in **event time**
instead, from when the events happened. Declare a `DeadlinePolicy` on its class or
instance:

```python
from sagaz.choreography import DeadlinePolicy

class Orders(ChoreographedSaga):
    deadline_policy = DeadlinePolicy(axis="event", allowed_lateness=10)  # seconds or a timedelta
    # or: DeadlinePolicy.event_time(allowed_lateness=timedelta(seconds=10))

await orders.begin("order.created", data, deadline=30)
```

With this policy:

- The deadline runs from the first event's `created_at`: 30 seconds of event time.
- An event that happened before the deadline is on time, as long as it arrives within
  the allowed lateness. A completion that happened at second 20 and arrives at second 35
  completes the transaction.
- If no completion happened before the deadline, the engine compensates when the
  deadline plus the allowed lateness has passed: at second 40 here, on its clock.

`begin()` puts the deadline on the first event, and every event of the transaction
carries it on. So each participant judges each event it receives without a store
lookup, even a participant that did not choose event time.

Use event time when the compensation must find every action. A processing-time deadline
stays on the owner, so it can race a completion. Participants that receive the
completion first forget their actions, and the compensation then has less to undo. Give
`allowed_lateness=0` to keep the same bound as processing time.

An event-time deadline trusts the publishers' clocks. Keep them synchronised, and see
[Clock skew](../../reference/time-axes.md#clock-skew) before you choose it.

## What happens to a late event

An event is **late** when it happened at or after the deadline, or arrives after the
allowed lateness. No participant acts on a late event:

- Its handler does not run. The transaction is being compensated, and an action taken
  now would race the compensation.
- A late completion does not clear the deadline. A participant **holds** its actions
  until the owner's compensation undoes them, so the tracker ends `rolled_back`.
- The owner publishes `choreography.compensate` with `reason="late event"`, as if the
  deadline had expired. It claims the deadline first, so a late event and an expiring
  deadline compensate once.
- Each participant counts the event with `outcome="late"` and logs both its event time
  and its recording time.

A participant stops holding when the owner's compensation or an on-time completion
arrives. Otherwise it forgets its actions after `ChoreographyEngine(late_completion_hold=300)`
seconds: the owner judged the completion on time. Holds are kept in the process, so one
pending when the engine stops is not settled after a restart.

[Late events](../../reference/time-axes.md#late-events) lists every case, the order of
the checks and what the compensation request carries.

## Choose the policy for a transaction or an engine

A transaction can choose its own policy, and an engine can give one to all its
participants:

```python
await orders.begin(
    "order.created", data, deadline=30,
    deadline_policy=DeadlinePolicy.event_time(allowed_lateness=10),  # this transaction only
)

engine = ChoreographyEngine(bus, deadline_policy=DeadlinePolicy.event_time(allowed_lateness=10))
```

`begin()` takes the first policy it finds, in this order:

1. `begin(deadline_policy=...)`, for that transaction;
2. the participant's `deadline_policy`, if its class or instance declares one;
3. the engine's `deadline_policy`;
4. processing time.

A declared `DeadlinePolicy()` counts at step 2. It keeps processing time under an
engine whose default is event time. The owner keeps the policy with the deadline, so a
restart or another replica measures it as it was begun.

Give the policy to the participant or the engine when participants of older releases
may relay the owner's events. [Configuring it](../../reference/time-axes.md#configuring-it)
explains why, and lists what each level refuses.

## Report transactions that stopped moving

The tracker can report transactions that have stopped moving, without compensating
them:

```python
tracker = ChoreographyTracker(bus, saga_log=log, stall_after=300)
```

```bash
sagaz choreography status <correlation-id> --saga-log-url postgresql://... --stall-after 300
```

The tracker reports an executing transaction with no event for `stall_after` seconds as
`stalled`. It computes the status when you read it and never stores it.
