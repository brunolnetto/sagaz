# Running choreography

Scaling the tracker, its metrics, traces, listeners and analytics, and the measured
performance of the choreography engine. How choreography works and how to write
participants is in [Saga choreography](../library/choreography.md).

## Scaling the tracker

One tracker sees every event of every transaction. To spread that work, cut the
correlation ids into partitions and run one tracker per partition (#741): each
transaction has one owner, which receives its events in the order the bus delivers them
and announces it to its listeners once. A single tracker stays the default, unchanged.

```python
from sagaz.choreography import (
    ChoreographyTracker,
    EventBus,
    PartitionedBus,
    PartitionedTrackers,
    partition_of,
)
from sagaz.core.storage.saga_log import InMemorySagaLogStore

bus, log = EventBus(), InMemorySagaLogStore()

# In one process: four trackers, each owning a quarter of the transactions.
trackers = PartitionedTrackers(bus, 4, saga_log=log, completion_events={"order.shipped"})
await trackers.start()
status = await trackers.status("order-42")  # asked of its owner
await trackers.stop()

# One tracker per process: this one owns partition 2 of 4.
tracker = ChoreographyTracker(PartitionedBus(bus, 2, 4), saga_log=log)
assert partition_of("order-42", 4) in range(4)
```

`partition_of(correlation_id, n)` is a CRC-32 of the id modulo `n`: the same in every
process and every run. Events without a correlation id belong to partition 0 (a tracker
ignores them). `PartitionedBus` is a view of a bus: what subscribes to it receives only
its partition's events, whatever the event type; it publishes to the bus beneath, and
has no lifecycle of its own (start and stop the bus itself). `PartitionedTrackers` takes
the tracker's own arguments and gives them to each tracker, so they share a store and
listeners; `retention_grace` and `max_transactions` apply to each tracker, so *n*
trackers hold up to *n* times `max_transactions` ended transactions.

| Bus | How the trackers split the work | Order per transaction | A key's owner |
|---|---|---|---|
| In-process `EventBus` | `PartitionedTrackers(bus, n)` | publish order | fixed |
| Kafka | the trackers share a consumer group, for example `KafkaEventBusConfig(consumer_group="sagaz-trackers", consumer_name=<unique>)`, without a view. The bus keys each message by correlation id, so a transaction stays on one topic partition, and the group gives each partition to one tracker. More trackers than topic partitions sit idle | partition order | moves on a rebalance |
| Redis Streams | with partitioned streams (#855): every bus has `RedisStreamsBusConfig(partitions=n)`, and each tracker reads only its stream, `read_partitions=(i,)`, in a consumer group of its own (`consumer_group=f"sagaz-tracker-{i}"`), without a view. Without them, each tracker reads every event through `PartitionedBus(bus, i, n)` | stream order: one stream per transaction, one consumer per group | fixed |
| RabbitMQ | with a consistent-hash exchange (#855): each tracker consumes a queue of its own with `RabbitMQEventBusConfig(partitioned=True, queue_name=f"sagaz.tracker.{i}", prefetch_count=1)`, without a view; its queue is bound to `<exchange_name>.by-saga`, which hashes the `saga_id` header every message carries (broker plugin `rabbitmq_consistent_hash_exchange`). Without it, each tracker reads every event through `PartitionedBus(bus, i, n)` | queue order: `prefetch_count=1` handles one message at a time | fixed while the trackers' queues stay bound |

A Redis consumer group shares its messages among its consumers in turn, not by key, so
two trackers in one group would each get some events of the same transaction. With
`partitions=n`, an event goes to the stream `<stream_name>.<i>`, `i` being
`partition_of(saga_id, n)`: each tracker reads only its stream, so it receives only its
share, while every participant reads them all (the default). Every service on the
stream must use the same `partitions`. On RabbitMQ, `partitioned=True` binds a tracker's
queue to a consistent-hash exchange fed by the topic exchange, so each transaction goes
to one tracker's queue, whole and in order; give a partitioned tracker a queue name of its
own (a queue once bound to the topic exchange stays bound). Without either, a group or a
queue per tracker reads every event and drops the others': reading grows with the
trackers, but the folds, the store writes and the listener calls are shared out.

The guarantees, with several trackers:

- **Order per transaction.** A transaction's events reach its owner in the order of the
  table above. The fold still puts them in causal order when they arrive out of it.
- **Announced once.** With one owner per key, each transaction's `on_saga_start`,
  `on_saga_complete` and `on_saga_failed` are announced once across the trackers, as with
  one tracker. The listeners are each tracker's own: a listener that counts, counts per
  process.
- **Rebalances.** A fixed owner never changes. On Kafka, a partition moves when a tracker
  joins or leaves the group. Its new owner resumes from the last committed offset, and
  the bus commits after each event's handlers, so an event in flight during the move can
  reach both the old and the new owner. What that does depends on where the status is
  kept:

| The tracker's state | Several trackers |
|---|---|
| The unified saga log (`saga_log=`) | **Safe**, also across rebalances. The status is a projection of the log, and the tracker moves the transaction row with a compare-and-set, recording a `TransactionStatusChanged` entry: of two trackers that fold the same change, the one whose write succeeds tells its listeners, and the other, refused with a `ConcurrencyError` or finding the row already moved, tells nobody. So `on_saga_complete` and `on_saga_failed` are announced at most once across trackers, and so is `on_saga_start` (#855): the tracker that sees a transaction's first event claims its start on the log (an insert-if-absent of a reserved activity, `__sagaz_tracker` / `sagaz:saga_start`), and only the one whose claim is stored announces it, a first event redelivered to a new owner included |
| A saga storage (`storage=`) | Safe with fixed owners. On Kafka, during a rebalance two trackers can read and write the same record at once, and the last write wins: an event's fold can be lost, and an end announced twice |
| In memory (neither) | Fixed owners only. On Kafka, a moved partition's new owner knows nothing of its transactions: it folds them from the next event it receives, and announces their start again |

So on Kafka, keep the trackers' state in the unified saga log, or keep their number
fixed while they run.

## Analytics

With `sagaz[analytics]`, the analytics pipeline reads the tracker's records from the
same saga storage and reports on choreographed transactions:

```python
from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries
from sagaz.core.tenant import system_scope

with SagaAnalyticsPipeline(saga_storage) as pipeline:
    with system_scope():                       # every tenant
        await pipeline.run()
    pipeline.query(SagaQueries.CHOREOGRAPHY_SUMMARY)       # per flow: outcomes, compensation rate, durations
    pipeline.query(SagaQueries.CHOREOGRAPHY_PARTICIPANTS)  # failures caused, actions undone, compensation failures
    pipeline.query(SagaQueries.CHOREOGRAPHY_HOP_LATENCY)   # p50/p95/p99 from cause to effect, per participant
    pipeline.query(SagaQueries.CHOREOGRAPHY_ARRIVAL_DELAY) # p50/p95/p99 from event time to recording time
    pipeline.query(SagaQueries.CHOREOGRAPHY_FAILURES)      # where and why transactions fail
```

A transaction's **flow** is the type of its first business event, such as
`order.created`. **Hop latency** is the time from an event to the event a participant
published in response: handling plus bus delivery. **Arrival delay** is the time from
an event's `created_at` to when the tracker (or the saga log) recorded it: delivery only,
clock skew included ([time axes](../reference/time-axes.md#arrival-delay)). `sagaz monitor --storage-url ...`
serves the same reports at `/api/v1/analytics/choreography*`.

## Metrics

| Metric | Labels |
|---|---|
| `sagaz_choreography_events_total` | `participant`, `event_type`, `outcome` (`handled`, `failed`, `recovered`, `skipped`, `stopped`: [forward recovery](../library/choreography.md#forward-recovery-after-a-pivot), `duplicate`, `after_compensation`, `after_completion`, `late`: [late for an event-time deadline](../library/choreography.md#event-time-deadlines-and-allowed-lateness), `tenant_refused`) |
| `sagaz_choreography_arrival_delay_seconds` | `participant`, `event_type`, `outcome` (as above, without `duplicate`). Histogram of each delivery's `recorded_at − created_at`, observed once per delivery the participant acts on or refuses; a negative delay (clock skew) is observed as 0. See [Arrival delay](../reference/time-axes.md#arrival-delay) |
| `sagaz_choreography_arrivals_skewed_total` | `participant`, `source` (the publisher). Deliveries recorded before their event time: the publisher's clock is ahead |
| `sagaz_choreography_handler_seconds` | `participant`, `event_type` |
| `sagaz_choreography_compensations_total` | `participant`, `outcome` (`undone`, `failed`, `kept` by a pivot; `undone_late`, `failed_late`, `kept_late`: [a handler that completed after its compensation](../library/choreography.md#a-handler-still-running-when-its-transaction-is-compensated)) |
| `sagaz_choreography_events_without_lineage_total` | `participant`, `source` (the producer). Events delivered with a cause and no lineage leading to it: a producer older than 2.6.0, see [Pivots](../library/choreography.md#pivots) |
| `sagaz_choreography_deadlines_expired_total` | `participant`. Includes compensations a late event asked for |

## Tracing and listeners

With `opentelemetry` installed, every handler and every compensation runs in a span,
and each event carries the trace context of the span that published it. So a
transaction is **one trace**, across participants and services: `begin()` opens it
(a child of your current span, if any), each handler's span is a child of the span
that published its event, and the events a handler emits continue from there. A
failed handler's span is an error, and the compensation it causes is its child:

```text
orders begin order.created
└── inventory handle order.created
    └── payments handle stock.reserved        ✗ card declined
        └── inventory compensate transaction choreography.compensate
            └── inventory compensate order.created
```

Spans are named `<participant> <operation> <event type>` and carry
`sagaz.participant`, `sagaz.event_type`, `sagaz.event_id`, `sagaz.correlation_id`
and `sagaz.tenant_id`. Their instrumentation scope is `sagaz.choreography`, and they
go to the global tracer provider you configure.

The listeners of orchestrated sagas work too, at two levels, because in a
choreography no participant sees the whole transaction: each one knows its own
steps, and only an observer of every event knows how the transaction ended.

```python
from sagaz.choreography.tracker import ChoreographyTracker
from sagaz.core.listeners import LoggingSagaListener, MetricsSagaListener

# What each participant on this engine does: its steps and compensations.
engine = ChoreographyEngine(bus, listeners=[LoggingSagaListener()])
# How each transaction ends: once per transaction, whatever the participants.
tracker = ChoreographyTracker(bus, completion_events={"order.completed"},
                              listeners=[MetricsSagaListener()])
```

| Hook | Called by | When |
|---|---|---|
| `on_step_enter` / `_success` / `_failure` | The engine | A handler runs, succeeds, or still raises after its retries. The saga name is the participant, the step is the event type |
| `on_compensation_start` / `_complete` / `_failed` | The engine | Each of the participant's compensations |
| `on_saga_start` | The tracker | It first records the transaction |
| `on_saga_complete` | The tracker | The transaction becomes `completed` |
| `on_saga_failed` | The tracker | It becomes `rolled_back` or `failed`; the error carries the failing participant's reason |

The tracker's hooks use the saga name `choreography`. Their `ctx` holds the correlation
id, the tenant, `initiators` (the participants that started it), `participants` and
`status`. Give each transaction one tracker: two that observe the same transactions
would each tell their listeners. To run several, partition them
([Scaling the tracker](#scaling-the-tracker)).

Listeners run on the hot path: a handler, or the tracker's observation of an event,
waits for them. A listener that raises is logged and ignored, and an async listener
call that takes longer than `listener_timeout` seconds (an engine and tracker
argument, default 5) is cancelled, logged and skipped. Keep listeners quick, and hand
slow work (an HTTP call, a write to another system) to a queue of your own.

The tracker can take its listeners off the observation path itself (#740):

```python
tracker = ChoreographyTracker(bus, completion_events={"order.completed"},
                              listeners=[MetricsSagaListener()],
                              listener_dispatch="queued",    # default "inline"
                              listener_queue_size=1000,      # announcements pending
                              listener_drain_timeout=10)     # seconds, for stop()
await tracker.start()
...
await tracker.stop()  # makes the queued announcements, or logs those it drops
```

With `"queued"`, `observe()` records the event, plans the hooks its status change
calls, appends them to a queue and returns; one worker task calls the listeners.

- **Order, and once per hook.** Announcements run in the order the changes were
  observed, one listener call at a time, so a transaction's `on_saga_start` comes before
  its `on_saga_complete` or `on_saga_failed`. Each change is planned once, with the
  `ctx` it had then, so in this tracker process each transaction is still announced
  once per hook (`stop()` may drop announcements still queued past
  `listener_drain_timeout`, and logs them).
- **Backpressure.** When more than `listener_queue_size` announcements are pending,
  `observe()` waits until the worker makes room: the bus consumer slows down, and no
  announcement is dropped. The wait is bounded by the listeners themselves, each async
  call cut at `listener_timeout`. Events a listener publishes, observed while it runs,
  do not wait (that would deadlock). `sagaz_choreography_listener_waits_total` counts
  the waits.
- **Errors** stay per listener, as inline: one that raises or times out is logged and
  skipped, and the others are still called.
- **Stop.** `stop()` unsubscribes, then waits up to `listener_drain_timeout` seconds
  (`None`: as long as it takes, `0`: not at all) for the queue to drain. What is left
  is logged as a warning naming the hooks, counted in
  `sagaz_choreography_listener_discarded_total`, and dropped. Call `stop()` before
  reading what the listeners collected.

`"inline"` stays the default: `observe()` returns after the listeners ran, which code
and tests that read a listener right after an event rely on, and it needs no `stop()`.
Choose `"queued"` when a listener may be slow. Only the tracker's hooks are queued; a
participant's step and compensation hooks still run inline in its handler.

On the in-memory `EventBus`, wildcard subscribers such as the tracker run before an
event's handlers, so they see each event before its effects. Across services, events
of one transaction can still arrive out of causal order ([#628]).

## Performance

With the in-memory bus on a laptop, the engine dispatched about 24,800 events/s with
a p99 of 0.07 ms per delivery, including deduplication, tenant scoping and metrics
(`tests/integration/test_choreography_performance.py`, marker `performance`). Over a
real broker, the broker's own latency dominates.

The same file guards the tracker (#741). On a laptop, a tracker kept in memory observed
5,000 to 14,000 events/s from run to run, and four partitioned trackers on one bus as
many (each event is observed once, by its owner, never once per partition). It kept
about 15 MiB per 10,000 transactions of two events. On the unified log it reads two log rows per
event, however long the transaction: 1,201 for a chain of 601 events, where folding the
whole transaction again for each event read 180,901 (#738). The tests assert counts and
ratios, and time and memory bounds about ten times beyond these figures, so that a loaded CI
runner does not fail them.

[#628]: https://github.com/brunolnetto/sagaz/issues/628
