# Time and ordering

The services of a distributed transaction have different clocks. This page collects what
the documentation says about time and order; the normative rules Sagaz follows are in
[Time axes in choreography](../reference/time-axes.md).

## The established idea

### Order is causal

Timestamps from different services cannot order events across services. Order comes from
causality: an event's `causation_id` names the event whose handling produced it
(Lamport's happened-before). Within one store, the log's `sequence` orders what that store
recorded.

### Watermarks and allowed lateness

A deadline measured in **event time** starts from the first event's `created_at`. An
event counts as on time when its own event time is before the deadline, even if it arrives
later, up to an **allowed lateness**: how long after the deadline the engine still waits
for events that concluded in time. The engine compensates when the deadline plus the
allowed lateness has passed on its clock and no completion with an event time before the
deadline has arrived. This is the watermark of the Dataflow model: lateness bounds how long
to wait for the past.

## How Sagaz applies it

A choreographed transaction runs across services with different clocks. Sagaz keeps two
times for each event and states which one each decision uses (#628).

| Axis | Question | Where it lives |
|---|---|---|
| **Event time** | When did the action conclude, at the participant that published it? | `Event.created_at`; `LogEvent.occurred_at` on the saga log |
| **Recording time** | When did this store, or this participant, record it? | `recorded_at` on the saga log entry; `consumed_at` / `handled_at` on a participant's delivery record |

- **Event time** is set once, by the publisher, after its handler concluded: `emit()`
  publishes the result of a finished action. It travels with the event and never changes.
  It comes from the publisher's clock.
- **Recording time** is set by whoever records the event, on its own clock: the saga log
  when it appends the entry, and each participant when it records the delivery. One event
  has one event time and one recording time per place that recorded it. Both records are
  append-only, so "what had this store recorded at 14:00?" has an answer.
- **Arrival delay** is `recorded_at − created_at` for one hop. Because the two times come
  from different clocks, the value includes clock skew and can be negative. It is a
  measure of lateness, not of order. See [Arrival delay](../reference/time-axes.md#arrival-delay).

| Decision | Axis |
|---|---|
| The tracker's status | Neither clock: the status is derived from the set of facts seen (a failure, the compensations, the completion), so the arrival order does not change it |
| The order of a transaction's events, as reported | Causal: an event comes after its cause; events with no causal relation keep the recording order (`sequence`) |
| When a transaction started and ended (`started_at`, `ended_at`) | Event time of the events that started and ended it, in causal terms, never of the event that happened to arrive last |
| A deadline (#449) | Processing time by default, as today; event time when configured (see [Deadlines and allowed lateness](../reference/time-axes.md#deadlines-and-allowed-lateness)) |
| A join's window (#629) | The participant's deadline policy, as a deadline: processing time by default, event time when configured ([joins](../library/choreography/index.md#wait-for-several-events-joins)) |
| Whether a late event is acted on | The transaction's state, then event time (see [Late events](../reference/time-axes.md#late-events)) |

## Limitations

**The risk of event-time deadlines.** An event-time deadline trusts the publishers'
clocks. The deadline runs from the first event's `created_at`, on the initiator's clock,
and each event is judged by its own `created_at`, on its publisher's:

- a publisher whose clock is **ahead** makes an on-time event look late: the owner does
  not act on it and compensates the transaction;
- a publisher whose clock is **behind** makes a late event look on time: it is accepted;
- an initiator whose clock is behind ends the deadline early, by everyone else's clocks;
  ahead, late.

The allowed lateness absorbs delay in transit, not skew: skew moves the event time
itself. Keep clocks synchronised (NTP) where event-time deadlines are used, watch
`sagaz_choreography_arrivals_skewed_total`, and keep the processing-time default where
the publishers' clocks cannot be trusted.

## Literature

- Akidau et al., *The Dataflow Model* (VLDB 2015): event time, processing time,
  watermarks and allowed lateness.
- Lamport, *Time, Clocks, and the Ordering of Events in a Distributed System* (1978).
- Data Vault: the load date (recording time) kept apart from the business effective date
  (event time).
