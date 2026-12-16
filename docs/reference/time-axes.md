# Time axes in choreography

A choreographed transaction runs across services with different clocks. Sagaz keeps two
times for each event and states which one each decision uses (#628). This page is the
contract, and it describes shipped behaviour: recording time (#747), causal order (#748),
allowed lateness (#749), arrival delay (#750), the completion tombstone (#816) and the
deadline every participant shares (#817). The
one exception is the [join window](#a-joins-window-629), which #629 will implement.

## The two axes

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
  measure of lateness, not of order. See [Arrival delay](#arrival-delay).

`Event` has an optional `recorded_at`. It is `None` on an event being published, and set
on an event read back from a store. An envelope without it, written before this field
existed, reads as `None`.

## Recording time in the stores

- **The saga log** sets `LogEvent.recorded_at` when it appends an entry. A writer cannot
  choose it: a value on the entry being written is ignored. `write()` returns the stored
  entries with it, and `events()` and the exporters' `read_committed()` read it back.
  - PostgreSQL: the `recorded_at TIMESTAMPTZ` column defaults to `now()`, the database's
    clock when the write's transaction began. Every service writing to the log shares
    that one clock, and all the entries of one write get the same time.
  - SQLite and memory: the store's clock, once per write.
- **A choreography event** read back from the log (`from_log_event`, as the tracker's
  status projection does) carries the entry's `recorded_at`. `to_log_event` does not copy
  an event's own `recorded_at` into the log: the log records its own. `Event.to_dict()`
  includes `recorded_at` only when it is set, so a published envelope is unchanged and
  the schema registry envelope has no such field.
- **A participant's delivery record** (`saga_delivery`) keeps its recording time in
  `consumed_at`: when that participant recorded the delivery (and, after it was handled,
  when it finished); the participant state stores of the classic layout call it
  `handled_at`. The columns keep their names.
- **Exports.** The PostgreSQL and SQLite exporter reads and the CDC reader carry
  `recorded_at` in each `LogEvent`. The Fluss table, and so its Iceberg tier, the Flink
  SQL reports and the Iceberg metrics, does not have the column yet: adding it to a table
  created by an earlier release needs a schema migration. The DuckDB analytics tables are
  built from the tracker's records; see [Arrival delay](#arrival-delay) for the recording
  time they keep.

## Order is causal

Timestamps from different services cannot order events across services. Order comes from
causality: an event's `causation_id` names the event whose handling produced it
(Lamport's happened-before). Within one store, the log's `sequence` orders what that store
recorded.

| Decision | Axis |
|---|---|
| The tracker's status | Neither clock: the status is derived from the set of facts seen (a failure, the compensations, the completion), so the arrival order does not change it |
| The order of a transaction's events, as reported | Causal: an event comes after its cause; events with no causal relation keep the recording order (`sequence`) |
| When a transaction started and ended (`started_at`, `ended_at`) | Event time of the events that started and ended it, in causal terms, never of the event that happened to arrive last |
| A deadline (#449) | Processing time by default, as today; event time when configured (see below) |
| A join's window (#629) | Event time, with allowed lateness ([not implemented yet](#a-joins-window-629)) |
| Whether a late event is acted on | The transaction's state, then event time (see below) |

**A missing predecessor.** An event can arrive before its cause, for example from another
partition. It is folded into the status at once, since the status does not depend on
order. In the reported order, it is placed after the events already recorded and marked as
waiting for its cause; when the cause arrives, it moves after it. Nothing waits for a
cause that never comes.

### In the tracker

`ChoreographyTracker` keeps a transaction's events (`TransactionStatus.events`) in this
order, whether it keeps them in memory, in a saga storage or reads them from the unified
saga log:

- The order is a stable topological sort: an event comes after the event its
  `causation_id` names; among events whose causes are already placed, the one recorded
  first comes first. The recording order is the log's `sequence`, or the arrival order
  for the in-memory and saga-storage trackers. A redelivered event keeps its place next
  to the first copy.
- An event whose cause has not been seen carries `"cause_pending": true`. When the cause
  arrives, the event moves after it and the key is removed. An event whose cause never
  comes keeps it. `sagaz choreography status --events` prints it as `[cause pending]`.
- `TransactionStatus.started_at` is the event time of an uncaused event (not a
  compensation order); with several initiators, the earliest. Until one is seen, the
  earliest event waiting for its cause stands in for it.
- `TransactionStatus.ended_at` is set once the transaction ended. Completed: the event
  time of the first completion event, in causal order. Rolled back, partially committed
  or failed: the event time of the causally last compensation fact (the compensation
  order and the reports). Unrelated candidates are told apart by their event time, the
  only tie-break that does not depend on arrival. A late event does not move it.
- On the unified saga log, the transaction row's `ended_at` and the
  `TransactionStatusChanged` event that ends it take that event time, never before the
  transaction started (#653).
- The analytics table `fact_choreography_transaction` takes `started_at` and `ended_at`
  from the tracker, and `fact_choreography_event` lists the events in causal order.
- An ended transaction stays in the tracker's memory for `retention_grace` seconds (300
  by default) after the tracker saw it end, in processing time on its clock (#739). A
  tracker without a store does not fold an event that arrives after that: the
  transaction keeps the status it ended with, and nothing is announced again. Give it a
  grace at least as long as `allowed_lateness` plus `late_completion_hold`, so the
  compensation that answers a late completion is folded. On the unified log and in a
  saga storage the status is read back, so the grace only costs a re-read. See
  [the tracker](../library/choreography.md#status-of-a-transaction).

## Deadlines and allowed lateness

A deadline keeps today's meaning unless configured otherwise: the engine of the
participant that called `begin(deadline=...)` measures it on its own clock, from the
moment it recorded the transaction (processing time). Nothing delivered before #628
changes meaning.

A deadline measured in **event time** starts from the first event's `created_at`. An
event counts as on time when its own event time is before the deadline, even if it arrives
later, up to an **allowed lateness**: how long after the deadline the engine still waits
for events that concluded in time. The engine compensates when the deadline plus the
allowed lateness has passed on its clock and no completion with an event time before the
deadline has arrived. This is the watermark of the Dataflow model: lateness bounds how long
to wait for the past.

### Configuring it

The axis is chosen for each transaction the participant that owns the deadline begins.
It declares one for all of them, an engine for all its participants, or `begin()` for
one (#818):

```python
class Orders(ChoreographedSaga):
    deadline_policy = DeadlinePolicy(axis="event", allowed_lateness=10)

await orders.begin("order.created", data, deadline=30)
await orders.begin("order.created", data, deadline=30, deadline_policy=DeadlinePolicy())
engine = ChoreographyEngine(bus, deadline_policy=DeadlinePolicy.event_time(10))
```

- Precedence: `begin(deadline_policy=...)`, then the participant's declared
  `deadline_policy` (a declared `DeadlinePolicy()` counts), then the engine's
  `deadline_policy`, then processing time. `begin(deadline_policy=...)` needs
  `deadline=`; a value that is not a `DeadlinePolicy` raises `TypeError`.
- The policy is decided at `begin()` and kept with the deadline: `event_due_at` is set
  only for event time, so nothing else is stored, and a restart measures it as begun.

- `DeadlinePolicy()` (`axis="processing"`) is the default. `allowed_lateness` (seconds or
  a `timedelta`, at least 0) needs `axis="event"`. Anything else raises
  `SagaDefinitionError` where the policy is written.
- The participant's state keeps the deadline in event time (`event_due_at`) next to when
  the engine compensates (`due_at`, the deadline plus the allowed lateness). Memory,
  SQLite, PostgreSQL and the unified saga log keep both, so the deadline survives
  restarts and replicas share it as before.
- Every participant judges every event of the transaction that it receives: its handlers'
  events and the completion events. The deadline travels with the transaction's events
  (#817, see [Sharing the deadline](#sharing-the-deadline)), so judging needs no store
  lookup.
- The watcher's request carries `reason="deadline exceeded"`, `deadline` (in event time),
  `deadline_axis: "event"` and `allowed_lateness_until`.

## Late events

What happens to an event depends first on the transaction's state, then on its event time:

| The transaction is | The event | What happens |
|---|---|---|
| Rolled back (compensated by this participant) | any | Not acted on (#446): its handler does not run. Recorded in the participant's delivery record (its recording time), counted with `outcome="after_compensation"`, and logged with its event time and recording time |
| Completed (this participant received a completion event) | any business event but a completion event | Not acted on (#816): its handler does not run. Recorded in the participant's delivery record, counted with `outcome="after_completion"`, and logged with its event time and recording time. `ChoreographyEngine(act_after_completion=True)` runs the handler instead, as releases before #816 did |
| Executing, event-time deadline | Event time before the deadline, arrives within the allowed lateness | Accepted, handled normally |
| Executing, event-time deadline | Event time at or after the deadline, or arrives after the allowed lateness | Not acted on by any participant: its handler does not run, a completion does not clear the deadline nor make a participant forget its actions (it holds them). The owner compensates the transaction with `reason="late event"`, as if the deadline expired |
| Executing, processing-time deadline (the default) | any | Handled normally until the deadline fires, as before. A completion that races the deadline is a completion to the participants that receive it first (see [Sharing the deadline](#sharing-the-deadline)) |

A late event is never silently dropped: when it is not acted on, it is still recorded,
with its event time and its recording time.

For an event that is late for an event-time deadline:

- **Why the handler of a late event does not run.** The transaction is being
  compensated. An action taken now would race the compensation: recorded after this
  participant compensated, it would never be undone. Not running it is what the
  compensation tombstone does for an event that arrives after the compensation.
- **The compensation request** (`choreography.compensate`) names the late event as its
  cause (`causation_id`) and carries `reason="late event"`, `deadline` (in event time),
  `deadline_axis: "event"`, `late_event_id`, `late_event_type`, `event_time` (the event's
  `created_at`) and `recorded_at` (when the owner recorded it, on its clock).
- **Once.** The owner claims the deadline before publishing, as the watcher does. A late
  event that finds the deadline already claimed (it is expiring, or another late event
  came first) is not acted on and asks for nothing more. Other participants never
  publish a compensation for it.
- **Order of checks.** The delivery's claim (a duplicate is never late), the compensation
  tombstone (an undone transaction refuses the event as `after_compensation`, without
  claiming the deadline again), lateness, then the completion tombstone: a late
  completion does not complete the transaction, so a business event after it is judged
  late, not `after_completion`.
- **Counted and logged.** `sagaz_choreography_events_total{outcome="late"}`, and
  `sagaz_choreography_deadlines_expired_total` when it asked for compensation. The labels
  stay low-cardinality; the two times go to the warning log line and to the request.

### Sharing the deadline

`begin()` puts an event-time deadline on the first event, as `Event.deadline` (a
`SharedDeadline`), and `caused_by` copies it from cause to effect, as it does the trace
context (#563). On the wire it is an optional envelope field, a map of strings:

```json
"deadline": {"axis": "event", "owner": "orders",
             "deadline": "2026-01-01T00:00:30+00:00",
             "allowed_lateness_until": "2026-01-01T00:00:40+00:00"}
```

- `deadline` is in event time, the same for every participant: an event concluded at or
  after it is late everywhere. `allowed_lateness_until` is on the owner's clock; each
  participant compares its own recording time with it, so with arrivals at different
  moments (or clock skew), participants can disagree about an event that arrives near it.
- A participant that judges a completion late **holds** its actions: it does not forget
  them, nor remember the transaction as completed. The owner's compensation settles the
  hold (the actions are undone), and so does an on-time completion of the same
  transaction (they are forgotten). If neither comes within
  `ChoreographyEngine(late_completion_hold=...)` seconds (300 by default; on the
  participant's clock, from when it recorded the late completion), the owner judged the
  completion on time and the participant forgets its actions. `None` waits for the
  compensation however long it takes. Holds live in the engine's process: one pending
  when it stops is not settled after a restart (its actions stay in a durable state
  until a compensation arrives).
- Only the owner (`owner`, or a name it had: `formerly=`) claims the deadline in its state,
  which stays the source of truth for claiming, and compensates. It judges with the
  deadline the event carries, without a lookup on time; an event without one (from a
  publisher before #817, or relayed by one) is judged from its state, as before, if the
  owner may own an event-time deadline: its declared or engine policy is event time, or
  it began one with `begin(deadline_policy=...)` in this process (#818). Others, and
  participants using processing time only, do no lookup.
- `ChoreographyEngine(shared_deadlines=False)` ignores the deadline on events: only the
  owner judges, from its state, as before #817.

A **processing-time deadline does not travel**, and still races a completion. Whether
the owner's watcher fired before the completion reached the owner is known only on the
owner's clock; a participant receiving the completion first cannot tell, so it forgets
its actions as before. Closing that race would need every participant to hold every
completion near the deadline until the owner announces the outcome, a new event per
transaction. An event-time deadline (with `allowed_lateness=0` for the same bound)
closes it.

For an event that arrives after the transaction ended (completed or rolled back):

- **The tombstone.** Each participant remembers how its part of each transaction ended,
  compensated or completed. The memory state keeps the last `max_tracked_transactions`
  (10,000); SQLite and PostgreSQL keep it in `choreography_transactions`, and the unified
  saga log in the participant's `__transaction__` marker activity, until pruned. These
  records exist since #448, so stores written by earlier releases need no migration, and
  restarted replicas sharing the store refuse the same events. A compensated transaction
  stays compensated.
- **Duplicates first.** A delivery the participant already handled (the same
  `event_id`), including a redelivered completion event, is counted as `duplicate`,
  never as late. A completion event with a new `event_id` is not refused either: its
  handler runs, as before.
- **A compensation after a completion** (`choreography.compensate`) runs as it always
  did: the participant forgot its actions when the transaction completed, so it undoes
  nothing and reports `choreography.compensated` with empty `undone`, `failed` and
  `kept`. Its tombstone becomes compensated, and later business events are counted
  `after_compensation`. A pivot changes nothing here: it keeps actions done, and none
  are left to keep.
- **Fan-out on the in-process bus.** The `EventBus` delivers depth first: if one
  participant publishes the completion event while handling an event that other
  participants have not received yet, they receive it after the completion, and do not
  act on it. Publish the completion event once every branch is done.
- **Custom states.** A `ParticipantState` that does not implement `ended()` knows
  compensations only: its participants keep acting on events after a completion.

## Arrival delay

The arrival delay of one hop is `recorded_at − created_at`: when a participant recorded
the event, on its clock, minus the event time, on the publisher's. Every hop has its own:
in A → B → C, B's delay for A's event and C's delay for B's event are independent, and
the time B spent handling is in neither.

### The metric

`sagaz_choreography_arrival_delay_seconds` is a histogram, next to the other
choreography metrics:

- **Labels:** `participant` (the one receiving the event), `event_type` and `outcome`,
  the outcome of the delivery as `sagaz_choreography_events_total` counts it: `handled`,
  `failed`, `late`, `after_compensation`, `after_completion` or `tenant_refused`. No ids or timestamps.
- **Buckets** (seconds): 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30,
  60, 300, 900, 3600: from an in-process hop to a consumer catching up on a backlog.
- **The recording time** is the engine's clock (`_lateness.utcnow`) when the participant
  claimed the delivery: the same instant the late-event policy judges, so a `late`
  observation and the request's `recorded_at` agree.
- **Once per delivery** the participant acts on or refuses, after its claim. A duplicate
  that the claim refuses (deduplicated by `event_id`, counted as `outcome="duplicate"`)
  is not observed again. A delivery is observed when its outcome is known, so a handler
  that crashes the process is observed only when the redelivery is handled, with the
  redelivery's recording time: the delay then includes the time lost to the crash. As
  with the outcome counter, a crash between the observation and the end of the delivery
  can count it twice.
- **Not observed:** control events (`choreography.compensate`,
  `choreography.pivoted`), and events the participant receives but does not handle
  (a completion event it only uses to forget the transaction).
- **A negative delay** (the publisher's clock is ahead) is observed as 0, in the lowest
  bucket, and counted in `sagaz_choreography_arrivals_skewed_total{participant, source}`,
  where `source` is the publisher. Prometheus histograms have no negative buckets; this
  way the histogram's count is still the number of deliveries, and the counter says how
  many of its zeros are skew, and whose clock it is.

### The fields

The delay is available wherever both times are known. No stored format changes for it:

- `Event.arrival_delay` and `LogEvent.arrival_delay`: `recorded_at − created_at` (or
  `occurred_at`), a `timedelta`, negative under skew; `None` until a store recorded it
  (an event being published, an entry stored before #747).
- The tracker's events (`TransactionStatus.events`) have a `recorded_at`: when the
  tracker recorded the event, on its clock (`_lateness.utcnow`); for a tracker on the
  unified saga log, when the log appended it. A status stored before #750 has none, and
  still loads.
- The analytics table `fact_choreography_event` has `recorded_at` and
  `arrival_delay_ms`, the delay from the publisher to the tracker's (or the log's)
  record; `NULL` for events recorded before. A DuckDB file created by an earlier release
  gets the columns when the pipeline opens it. The report
  `SagaQueries.CHOREOGRAPHY_ARRIVAL_DELAY` (`/api/v1/analytics/choreography-arrivals`)
  gives p50, p95 and p99 per participant and event type, and how many were `skewed`.
- A participant's delivery record (`consumed_at`, `handled_at`) has the participant's
  recording time, but not the event time: the delay is in the metric, not in that table.

## Clock skew

Services' clocks drift. What skew does to each decision:

| Decision | Under skew |
|---|---|
| The tracker's status and the reported order | Unchanged: they do not read clocks (#748) |
| `started_at`, `ended_at` | The event times of the causal start and end, as their publishers' clocks said |
| Arrival delay | Includes the skew. A publisher clock ahead gives a negative delay, observed as 0 and counted as skewed; behind, an inflated one |
| A processing-time deadline (the default) | Unchanged: one clock, the owner's |
| An event-time deadline (#749) | Judged by `created_at`, as written: see below |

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

## A join's window (#629)

Not implemented yet. A join (#629) waits for several events of one transaction within a
window. The window will use the vocabulary of `DeadlinePolicy`: measured in event time,
from the event time of the first contribution, an event counting when its own
`created_at` is inside the window and it arrives within the allowed lateness; the
engine compensates once the window plus the allowed lateness has passed on its clock.
The late-event rules above apply to contributions, and so does the clock-skew risk.

## Compatibility

- Stores written before #747 have no `recorded_at`. Opening one adds the column
  (`ADD COLUMN IF NOT EXISTS` on PostgreSQL, the same on SQLite) without rewriting old
  rows: they are not backfilled from `occurred_at`, which is the other axis, so reading
  them gives `None`. Events copied by `unify()` from the old layout are recorded when the
  copy appends them.
- Envelopes without `recorded_at` stay valid. Publishers do not set it.
- Deadlines default to processing time. Event-time deadlines and allowed lateness are
  opt-in: per participant (`deadline_policy`), per engine or per transaction (#818).
- The envelope's `deadline` (#817) is left out when there is none, so events without an
  event-time deadline have the envelope they had. An envelope without it reads as an
  event without a deadline; keys added to it later are ignored. A participant on a
  release before #817 ignores the field, and drops it from the events it emits: the
  owner then judges those from its state. The schema registry's choreography envelope
  gets an optional `deadline` field (a map of strings, `null` by default), compatible
  both ways; serializers that do not auto-register need the new envelope registered.
  Redis Streams without a serializer adds a `deadline` stream field when there is one.
- The deadline tables (`choreography_deadlines`, `saga_deadline`) get a nullable
  `event_due_at` column when a store opens them (`ADD COLUMN IF NOT EXISTS` on
  PostgreSQL, a checked `ADD COLUMN` on SQLite). A deadline stored before reads as
  processing time. `unify()` copies the column when the old table has it.
- The completion tombstone (#816) needs no storage change: it reads how each
  participant's part of a transaction ended, which `choreography_transactions` and the
  log's `__transaction__` marker have kept since #448 and ADR-041. Refusing events after
  a completion is the new default; `ChoreographyEngine(act_after_completion=True)` keeps
  the old behaviour.
- The tracker's event dicts get a `recorded_at` (#750); a status stored before has none,
  and the analytics columns it feeds are `NULL`. `fact_choreography_event` gets
  `recorded_at` and `arrival_delay_ms` (`ADD COLUMN IF NOT EXISTS`).
- The tracker's status does not change: it was already independent of arrival order. Only
  the reported event order and `ended_at` move to causal terms (#748).
- A tracker status stored before #748 still loads: its events, saved in arrival order,
  are ordered again when read, `started_at` is derived from them, and so is `ended_at`
  for an undone transaction. A completed one stored then has no `ended_at`; analytics
  falls back to the latest event time for it, as before.

## References

- Akidau et al., *The Dataflow Model* (VLDB 2015): event time, processing time,
  watermarks and allowed lateness.
- Lamport, *Time, Clocks, and the Ordering of Events in a Distributed System* (1978).
- Data Vault: the load date (recording time) kept apart from the business effective date
  (event time).

See also: [Time and ordering](../concepts/time-and-ordering.md) in Concepts.
