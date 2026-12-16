# Saga choreography

In **orchestration** (sagaz's `Saga`), one coordinator runs the steps and, on
failure, the compensations. In **choreography**, there is no coordinator: each
service reacts to events and publishes its own, and a failure makes every service
undo its part. Design: [ADR-029](../architecture/adr/adr-029-saga-choreography.md);
issue #56.

## Orchestration or choreography?

| | Orchestration (`Saga`) | Choreography (`ChoreographedSaga`) |
|---|---|---|
| Control flow | One place defines the order of steps | Emerges from which service reacts to which event |
| Coupling | The orchestrator knows every service | Services only know event types |
| Failure handling | The orchestrator runs compensations in reverse | Each service undoes its own actions when told to compensate |
| Visibility | The saga's state is one record | Reconstructed from events by a tracker |
| Adding a step | Change the saga definition | Add a service subscribed to an event |
| Good fit | A workflow owned by one team; strict ordering; easy reasoning | Independent services owned by different teams; high fan-out; loose coupling |

Start with orchestration. Choreography pays off when no single team should own the
whole flow, but it is harder to follow, so use the tracker.

## A choreographed order

```python
from sagaz.choreography import ChoreographedSaga, Event, compensate, on_event


class Inventory(ChoreographedSaga):
    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        await stock.reserve(event.data["order_id"])
        await self.emit("inventory.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        await stock.release(event.data["order_id"])


class Payments(ChoreographedSaga):
    @on_event("inventory.reserved")
    async def charge(self, event: Event) -> None:
        await gateway.charge(event.data["order_id"], event.data["amount"])  # may raise
        await self.emit("payment.charged", event.data)

    @compensate("inventory.reserved")
    async def refund(self, event: Event) -> None:
        await gateway.refund(event.data["order_id"])


class Shipping(ChoreographedSaga):
    @on_event("payment.charged")
    async def ship(self, event: Event) -> None:
        await self.emit("order.shipped", event.data)
```

Each service runs an engine on its bus:

```python
from sagaz.choreography import ChoreographyEngine, create_event_bus

bus = create_event_bus("kafka")            # or "redis" (Redis Streams), "rabbitmq", "memory"
engine = ChoreographyEngine(bus, completion_events={"order.shipped"})
engine.register(Inventory())
await bus.start()
await engine.start()
```

`completion_events=` is deprecated (#758): declare the completion events once, in a
[`Choreography`](../reference/choreography-protocol.md) every service shares, and pass
`ChoreographyEngine(bus, choreography=checkout)` (and the same to the tracker). The
setting still works until 3.0, with a `DeprecationWarning`; see
[Versioning](../reference/choreography-protocol.md#versioning).

A transaction starts with `begin()`, which gives it a new correlation id:

```python
orders = ChoreographedSaga(name="orders")
engine.register(orders)
await orders.begin("order.created", {"order_id": "o-1", "amount": 40}, tenant="acme")
```

Give your own `correlation_id` (a request id, an order id) to make `begin` safe to
retry: a correlation id runs once per tenant, as a saga id does with `Saga.run`. A
second `begin` with it raises `SagaAlreadyExistsError` before anything is published;
`allow_rerun=True` starts the transaction anyway. The record is kept with the
participant state's handled deliveries, so it lasts as long as they do (see `prune`).
Participant names starting with `__sagaz_` are reserved.

### Without a subclass

The same participants can be built with `on()`, the counterpart of `Saga.add_step()` for
orchestration. A handler and its compensation receive the event and the participant,
which is how they publish their result:

```python
from sagaz.choreography import ChoreographedSaga, Event


async def reserve(event: Event, inventory: ChoreographedSaga) -> None:
    await stock.reserve(event.data["order_id"])
    await inventory.emit("inventory.reserved", event.data)


async def release(event: Event, inventory: ChoreographedSaga) -> None:
    await stock.release(event.data["order_id"])


inventory = ChoreographedSaga(name="inventory").on("order.created", reserve, compensation=release)
engine.register(inventory)
```

`on()` returns the participant, so calls chain. Handlers may be sync or async. A
participant uses one style: `on()` on a class with `@on_event` handlers raises
`SagaDefinitionError`, as do two handlers for one event type (in either style) and an
`on()` after `engine.register()`, which subscribes to the event types it knows then.

## What travels with an event

| Field | Set by | Meaning |
|---|---|---|
| `saga_id` / `correlation_id` | `begin()`, inherited by `emit()` | The business transaction |
| `tenant_id` | `begin()` (default: the current tenant scope), inherited | The tenant (ADR-020). Handlers run in that tenant's scope |
| `causation_id` | `emit()` | The `event_id` of the event being handled |
| `source` | `begin()` / `emit()` | The participant that published the event |
| `trace_context` | `begin()` / `emit()` / the engine's reports | The W3C trace context of the span that published the event (empty without OpenTelemetry) |
| `lineage` | `emit()` | The actions the event descends from: one `(event_id, participant)` per hop, the event handled and the participant that handled it. The last hop is `(causation_id, source)`. It tells which actions led to a [pivot](#pivots), and grows by one hop per step |
| `deadline` | `begin()` with an event-time `deadline_policy`, inherited | The transaction's event-time deadline (#817): its owner, the deadline in event time and `allowed_lateness_until`. Every participant judges lateness with it ([event-time deadlines](#event-time-deadlines-and-allowed-lateness)). Absent otherwise |

`emit()` only works inside a handler, because it continues that handler's
transaction. Use `begin()` to start one. Events published directly on the bus keep
whatever fields you set.

## Failure and compensation

### Retries and timeouts

A handler that raises is retried, as an orchestrated step is: it runs up to 4 times
(3 retries), each attempt limited to 60 seconds, with exponential backoff between
attempts. Set them per handler, or for every handler on the engine:

```python
@on_event("inventory.reserved", max_retries=5, timeout_seconds=10)
async def charge(self, event: Event) -> None: ...

participant.on("inventory.reserved", charge, max_retries=5, timeout_seconds=10)
engine = ChoreographyEngine(bus, default_max_retries=3, default_timeout=60.0)
```

> **Since 2.6.0 handlers are retried by default.** Before, a handler ran once. A
> handler with an external effect that is not idempotent (charging a card without an
> idempotency key, sending an email) can now run up to 4 times when it fails: make it
> idempotent, or give it `max_retries=0`.

Compensations are retried the same way; `@compensate(..., max_retries=,
timeout_seconds=)` overrides the engine's defaults.

### Compensation

When a handler still raises after its retries, the engine publishes a `choreography.compensate` event with
the failing participant, the event it was handling and the reason. Every
participant receives it, runs its `@compensate` methods for the actions it
completed **in that transaction**, newest first, and reports with
`choreography.compensated`. The failed action itself is not compensated, because it
never completed.

An action counts as completed once its handler emits its result, or returns. Use
`completion_events` so that participants can forget a finished transaction. Each
participant also caps what it remembers (`max_tracked_transactions`, 10,000 by
default).

Once a participant has compensated a transaction, it ignores that transaction's
business events: they are counted with `outcome="after_compensation"` and logged, but
their handlers do not run. A late event can come from another partition, a
redelivery or a slow producer. Without this rule it would perform an action that
nothing will undo. With it, compensating before or after an event leads to the same
state: compensation is commutative, as distributed sagas require.

The same holds once a participant has received a completion event: later business
events of that transaction are counted with `outcome="after_completion"` and logged
with their event time and recording time, and their handlers do not run, since no
compensation will come to undo them (#816). A completion event itself is not refused,
and a redelivery is counted as a duplicate first. A `choreography.compensate` after a
completion still runs, and undoes nothing: the actions were forgotten. Before #816,
handlers ran after a completion; `ChoreographyEngine(..., act_after_completion=True)`
keeps that behaviour. Each participant remembers its last `max_tracked_transactions`
ended transactions in memory; durable states keep them until pruned. See
[late events](../reference/time-axes.md#late-events).

#### A handler still running when its transaction is compensated

A handler can still be running when `choreography.compensate` arrives: it awaits a
payment provider while a deadline expires, or another branch fails. Its participant
has recorded nothing for it yet, so the compensation has nothing of it to undo, and
the participant ends its part of the transaction. When the handler then completes
(emits its result, or returns), its action is not recorded: the transaction ended.

Since #676 the participant undoes that action at once: it runs the action's
`@compensate` method, with its retries and timeout (the engine's defaults where the
method sets none), in a span, and the listeners' `on_compensation_*` hooks see it. It
then publishes a second `choreography.compensated` report for the transaction, with
`"late": true` and the action in `undone` (or `failed`, if the compensation still
raised). The tracker adds the second report to the first one: a transaction that ended
`rolled_back` stays `rolled_back`, and becomes `failed` if the late compensation fails.
It is counted in `sagaz_choreography_compensations_total` with `outcome="undone_late"`
or `"failed_late"`.

- **Once per action.** The participant state decides, in the step that would record
  the action, whether it came too late, and settles it: an action the compensation
  already undid (the handler emitted before it, and returns after) is not undone
  again, nor one handler that emits twice, nor a redelivery. In SQLite and PostgreSQL
  it is one database transaction with the record (a `choreography_settled` table keeps
  the settled actions until `prune()`); on the unified saga log, the write's guard
  drops the action in the write's transaction, and the late undo is claimed once in
  `saga_delivery`.
- **The handler's events are still published**, and the other participants ignore
  them: they compensated too (see above).
- **A pivot cannot be undone.** A pivot handler that completes after its participant
  compensated keeps its effect: this is the race described under [Pivots](#pivots).
  The participant logs it as an error, counts it with `outcome="kept_late"`, and its
  late report lists the action in `kept`; its `choreography.pivoted` notice makes the
  tracker report the transaction `partially_committed`.
- **It is not a late event.** Lateness, the tombstones and the holds of late
  completions judge the events a participant receives, before their handler runs. A
  handler already running is not judged again when it completes.
- **A custom `ParticipantState`** whose `record_action` returns `None` (written before
  #676) keeps the old behaviour: the action is not undone.

You can still model failures as domain events, for example a `payment.failed`
handled with `@on_event` as in ADR-029. The engine adds the generic path for
unexpected errors.

### Pivots

Some actions cannot be undone: a payment captured, a parcel handed to a carrier. Mark
their handler as a **pivot**, a point of no return:

```python
class Payments(ChoreographedSaga):
    @on_event("stock.reserved", pivot=True)
    async def charge(self, event: Event) -> None:
        await capture(event.data["order_id"])
        await self.emit("payment.captured")

payments.on("stock.reserved", charge, pivot=True)      # without a subclass
```

Once a pivot handler completes, a later failure no longer undoes what led to it:

1. The participant publishes `choreography.pivoted` when the handler emits its result,
   or returns. That is before anything the pivot causes.
2. Every participant receives it and remembers it. The notice's `lineage` names every
   action the pivot descends from: which participant handled which event.
3. A later `choreography.compensate` leaves those actions done: the pivot's
   **ancestors**, exactly as in an orchestrated saga. Everything else is undone as
   usual: what followed the pivot, and a branch beside it, even one that handled the
   same event as the pivot. The pivot's own action is never compensated, even if it
   has a `@compensate` method.
4. Each `choreography.compensated` report lists what was kept (`kept`), next to `undone`
   and `failed`, and the tracker reports the transaction as `partially_committed`.

In the order example, if shipping fails after `charge`: the stock stays reserved, the
payment stays captured, a label printed after the payment is cancelled, and the
transaction ends `partially_committed`, unless shipping recovers forward
([Forward recovery after a pivot](#forward-recovery-after-a-pivot)).

What to know:

- **The notice must arrive before the request to compensate.** It is published before
  anything the pivot causes, so a bus that delivers a transaction's events in order
  keeps the rule. A request to compensate that was already under way when the pivot
  completed (another branch failed at the same moment, or a deadline expired) may have
  undone an earlier action already: nothing coordinates the participants. Give the
  pivot's transaction a deadline that leaves it time to finish.
- **A participant is its `name`, not a process.** The lineage names participants by
  `name`, the key their state uses too: see [Who a participant is](#who-a-participant-is).
- **Every service must carry the lineage.** It travels in the event envelope
  (see [What travels with an event](#what-travels-with-an-event)). An event from a
  producer older than 2.6.0, or one built by hand without `caused_by`, has none, and
  the actions before it are not recognised as ancestors: they are undone. sagaz tells
  you when it happens: a participant that receives an event with a cause and no lineage
  leading to it logs a warning, once per producer, and counts it in
  `sagaz_choreography_events_without_lineage_total`. Watch that metric while services
  are upgraded one by one; it should stay at zero afterwards.
- **A pivot needs a durable state.** An engine that starts with a pivot participant and
  its state in memory logs a warning: after a restart, or in another replica, the
  participant does not know what led to the pivot.

#### Forward recovery after a pivot

A handler that fails after a pivot can recover forward instead of asking for compensation
([ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md)). Declare a
recovery handler for the event type, next to the handler:

```python
from sagaz import RecoveryAction
from sagaz.choreography import ChoreographedSaga, Event, forward_recovery, on_event


class Shipping(ChoreographedSaga):
    @on_event("payment.captured", emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        await book(event.data.get("carrier", "primary"))
        await self.emit("order.shipped")

    @forward_recovery("payment.captured", max_retries=3, timeout_seconds=30.0)
    async def ship_failed(self, event: Event, error: Exception):
        if isinstance(error, ConnectionError):
            return RecoveryAction.RETRY_WITH_ALTERNATE, {"carrier": "backup"}
        return RecoveryAction.MANUAL_INTERVENTION
```

Without a subclass: `shipping.on("payment.captured", ship, recover=ship_failed)`, where
`ship_failed(event, error, participant)`.

It is asked once the handler's own retries ran out, and only when the failed event
descends from a pivot whose notice the participant recorded. Before a pivot, the failure
compensates as usual. The participant carries out the answer in the same delivery:

| Answer | What happens |
|---|---|
| `RETRY` | The handler runs again with a full retry budget, at most `max_retries` times |
| `(RETRY_WITH_ALTERNATE, data)` | The same, on a copy of the event whose `data` has *data* merged over it: same event id, nothing republished. The action recorded, and later compensated, is the copy's |
| `SKIP` | The delivery ends: no action is recorded, no pivot announced, and only what the recovery handler emitted with `participant.emit(...)` follows. Nothing emitted: the transaction stays `executing` |
| `MANUAL_INTERVENTION` | The participant records a stop in its state and compensates nothing |

`COMPENSATE_PIVOT`, a bare `RETRY_WITH_ALTERNATE`, a malformed tuple, another value, a
recovery handler that raises or times out, and `RETRY` past `max_retries` stop too, as
in orchestration. The stop notice (`choreography.stopped`), the `forward_recovery`
status and the operator's resume and resolve come with
[#906](https://github.com/brunolnetto/sagaz/issues/906) and
[#907](https://github.com/brunolnetto/sagaz/issues/907).

- **Recovery is local policy.** A `Role` does not declare it. What the recovery handler
  emits follows the failed handler's rules: its `emits=`, and with `choreography=` its
  role (an undeclared type raises `ContractViolationError` in the recovery handler, which
  stops). A `SKIP` does not have to emit what the role expects of the handler.
- **The state must keep stops.** Every shipped state does; `register()` refuses a recovery
  handler on one that does not, and the engine warns about one in memory.
- **The delivery's lease covers the recovery retries.** A crash during them leaves the
  reservation to expire, and the redelivery starts again with a full budget. A redelivery
  of an event whose stop is open does not run the handler again.

## Delivery guarantees

Buses deliver at least once, so the engine deduplicates deliveries by `event_id`, per
participant (in memory, bounded to the last 100,000 deliveries, unless a durable state is
configured). While a handler runs, its delivery is reserved: a duplicate arriving
meanwhile is dropped. Once the handler succeeded, or failed and the compensation
request was published, the delivery is done for good and every later copy is dropped.
If the process dies in the handler, the reservation expires and the broker's
redelivery is handled then. A reservation lasts long enough for all the handler's
attempts (`(max_retries + 1) * timeout_seconds`, the backoffs and a minute; an hour for
a handler without a timeout); set it with `ChoreographyEngine(delivery_lease=seconds)`.
A redelivery before it expires is dropped, so a broker that redelivers only once may
need a longer redelivery delay or a shorter lease.
Handlers that call external systems should still be idempotent: a handler that died
after its external effect runs again. Without a durable state, the deduplication only
holds for the lifetime of the process.

Within one transaction, the buses deliver events in the order they were published:

| Bus | Ordering |
|---|---|
| Kafka | Per transaction. Events are keyed by correlation id, so a transaction's events share a partition. Events without one are keyed by type. |
| Redis Streams | Per stream: the whole topic is one ordered stream. |
| RabbitMQ | Per queue, with a single consumer per queue. |
| In-memory | Nested and depth-first: an event published by a handler is delivered before the handler returns. |

There is no ordering between different transactions. Participants still handle a
`choreography.compensate` that overtakes a business event correctly (see above).

## Deadlines

In orchestration, the coordinator times out a step. In choreography, nobody owns time
unless you give it an owner. Give a deadline to the participant that starts the
transaction:

```python
await orders.begin("order.created", data, deadline=30)   # seconds, or a timedelta
```

If no completion event (`completion_events`) arrives in time, that participant's engine
publishes `choreography.compensate` with `reason="deadline exceeded"`, and every
participant undoes its part. A completion or a compensation clears the deadline. Events
that arrive after the deadline hit the compensation tombstone and are not acted on.

The engine checks deadlines every `deadline_poll_interval` seconds (default 1). With a
durable state, deadlines survive restarts and replicas share them. A replica claims an
expired deadline for `deadline_lease` seconds (default 60) before publishing, so one
replica compensates. If it dies before the compensation is handled, another replica
publishes again after the lease. A second `choreography.compensate` is harmless:
participants have nothing left to undo. With the in-memory state, deadlines are lost
on restart.

### Event-time deadlines and allowed lateness

By default a deadline is measured in processing time, on the owner's clock from when
it recorded the transaction, as above. A participant can measure it in **event time**
instead (#749), declaring a `DeadlinePolicy` on its class (or instance):

```python
from sagaz.choreography import DeadlinePolicy

class Orders(ChoreographedSaga):
    deadline_policy = DeadlinePolicy(axis="event", allowed_lateness=10)  # seconds or a timedelta
    # or: DeadlinePolicy.event_time(allowed_lateness=timedelta(seconds=10))

await orders.begin("order.created", data, deadline=30)
```

- The deadline runs from the first event's `created_at`: 30 seconds of event time.
- An event that concluded before the deadline (its own `created_at`) is on time, even
  if it arrives later, as long as it arrives within the allowed lateness. A completion
  concluded at second 20 and delivered at second 35 completes the transaction.
- The engine compensates (`reason="deadline exceeded"`) once the deadline plus the
  allowed lateness passed on its clock, at second 40 here, if no completion concluded
  before the deadline arrived. The request carries `deadline` (in event time),
  `deadline_axis: "event"` and `allowed_lateness_until`.
- **A late event** is one that concluded at or after the deadline, or arrives after the
  allowed lateness. No participant acts on it: its handler does not run, and a
  completion does not clear the deadline nor make anyone forget their actions. The owner
  publishes `choreography.compensate` with
  `reason="late event"`, the late event as its cause, and the event's `event_time` and
  this participant's `recorded_at`. The handler does not run because the transaction is
  being compensated: an action taken now would race the compensation, as an event
  hitting the tombstone would. It is counted with `outcome="late"` and logged with both
  times.
- The owner claims the deadline before publishing, as the watcher does, so a late event
  and an expiring deadline compensate once.

**Every participant judges lateness** (#817). `begin()` puts the deadline on the first
event (`Event.deadline`: the owner, the deadline in event time and
`allowed_lateness_until`), and `emit()` carries it on, as it does the trace context. So
each participant judges each event it acts on (its handlers' and the completion events)
without a store lookup:

- a late event is not handled, counted with `outcome="late"` and logged with both times;
- a late completion does not make the participant forget its actions, nor remember the
  transaction as completed. It **holds** them until the owner's compensation arrives and
  undoes them, so the tracker ends `rolled_back`. An on-time completion of the same
  transaction also settles the hold, as a completion. If neither comes within
  `ChoreographyEngine(late_completion_hold=300)` seconds (on the participant's clock,
  from when it recorded the late completion), the participant forgets them: the owner
  judged the completion on time, since arrival is judged on the clock of whoever records
  it. `late_completion_hold=None` waits for the compensation however long it takes.
  Holds are kept in the process: one pending when the engine stops is not settled after
  a restart;
- only the owner compensates, under its claim on the deadline in its state (the source
  of truth), so the compensation is published once across its replicas.

The checks run in this order: the delivery's claim (a duplicate), the compensation
tombstone (an undone transaction refuses everything, without asking for compensation
again), lateness, then the completion tombstone (a late completion leaves none).

An event without the deadline, from a publisher that predates #817, is judged by the
owner alone, from its state, as before (see [the policy per transaction and per
engine](#the-deadline-policy-per-transaction-and-per-engine) for when the owner looks).
`ChoreographyEngine(shared_deadlines=False)` ignores the deadline on events: only the
owner judges, as before #817.

A **processing-time deadline does not travel**, so it still races a completion: if the
owner's watcher fires while a completion is on its way, participants that receive the
completion first forget their actions, and the compensation has less to undo. The
outcome depends on when the owner's watcher polls and when the completion reached the
owner, on its clock; nothing an event carries tells the participants which came first.
Use an event-time deadline (with `allowed_lateness=0` to keep the same bound) when the
compensation must find every action.

`allowed_lateness` needs `axis="event"`; an unknown axis or a negative lateness raises
`SagaDefinitionError`. The memory, SQLite, PostgreSQL and unified-log states keep
event-time deadlines (an `event_due_at` column, added to existing tables on open; a
deadline stored before reads as processing time). `begin()` refuses an event-time
deadline on a custom `ParticipantState` that does not implement `deadline()` and
`claim_deadline()`.

### The deadline policy per transaction and per engine

A transaction can choose its own policy, and an engine can give one to all its
participants (#818):

```python
await orders.begin(
    "order.created", data, deadline=30,
    deadline_policy=DeadlinePolicy.event_time(allowed_lateness=10),  # this transaction only
)

engine = ChoreographyEngine(bus, deadline_policy=DeadlinePolicy.event_time(allowed_lateness=10))
```

The policy of a deadline is, in this order:

1. `begin(deadline_policy=...)`, for that transaction;
2. the participant's `deadline_policy`, if its class (or instance) declares one. A
   declared `DeadlinePolicy()` counts: it keeps processing time under an engine whose
   default is event time;
3. the engine's `deadline_policy`;
4. processing time, the default when none is given anywhere.

The policy is decided once, at `begin()`, and kept with the deadline in the owner's
state: `event_due_at` is set for an event-time deadline and empty for a processing-time
one, so a restart or another replica measures it as it was begun. An event-time
deadline travels with the events as above, whichever level chose it, so participants
that did not opt in judge it from the envelope, without a lookup.

The owner looks a deadline up in its state only for an event that does not carry one
(relayed by a participant before #817, or with `shared_deadlines=False`), and only if it
may own an event-time deadline: its declared or engine policy is event time, or it began
one with `begin(deadline_policy=...)` in this process. A participant that only uses
processing-time deadlines never pays a lookup. After a restart, an owner that began
event-time deadlines only through `begin(deadline_policy=...)` judges envelopes that lost
the deadline again once it begins another one; until then its watcher still compensates
the transaction when the deadline plus the allowed lateness passed. Give the policy to
the participant or the engine when old participants may relay its events.

`deadline_policy` must be a `DeadlinePolicy` (`TypeError` otherwise), and
`begin(deadline_policy=...)` needs `deadline=` (`SagaDefinitionError`). A state that
cannot keep event-time deadlines refuses an event-time policy from any level at
`begin()`; a processing-time override lets it begin a deadline on an event-time
participant.

The tracker can also report transactions that have stopped moving, without
compensating them:

```python
tracker = ChoreographyTracker(bus, storage=saga_storage, stall_after=300)
```

```bash
sagaz choreography status <correlation-id> --stall-after 300
```

An executing transaction with no event for `stall_after` seconds is reported as
`stalled`. The status is computed when it is read and never stored.

Which clock each of these decisions uses (the publisher's event time, or the time a
store recorded the event) is defined in [time axes](../reference/time-axes.md), with
the late-event policy (#628).

## On the unified saga log

`ChoreographyEngine(bus, saga_log="postgresql://...")` keeps participant state on the
unified saga log (ADR-041). Each published event is then written to the log and to an
outbox in the same database transaction as the state change, and `engine.relay`
publishes the outbox. A crash can no longer lose the state change or the event. See
[Unified saga log](state/unified-saga-log.md#choreography-on-the-log).

## Durable participant state

A participant remembers which of its actions it may have to compensate, the
transactions it finished or compensated, and the deliveries it already handled. By
default this lives in the participant's memory, so a participant that restarts forgets
what to compensate and may handle a redelivered event again. Replicas of a participant
also do not see each other's actions: the replica that receives
`choreography.compensate` can only undo its own.

Give the engine a durable state to remove both limits:

```python
engine = ChoreographyEngine(bus, completion_events={"order.shipped"},
                            state="postgresql://...")   # or sqlite://<path>, or a ParticipantState
```

A state given as a URL is created by the engine, so `await engine.stop()` closes it
(its connection or pool), after the deadline watcher, the late-completion holds and
the relay have stopped. A `ParticipantState` object belongs to you: the engine never
closes it, so close it yourself (`await state.close()`) once every engine using it has
stopped. The same rule holds for `saga_log=`. Calling `stop()` twice is safe, and an
engine started again reopens its state.

Every replica of a participant (same `name`) shares its state, separated by tenant
(row-level security in PostgreSQL). In PostgreSQL, recording an action and ending its
transaction are serialized per transaction, so an action is never recorded after
compensation started. A delivery is reserved while its handler runs, so that a replica
receiving a copy meanwhile drops it; if the process crashes during the handler, the
reservation expires and the redelivery is handled (see [Delivery guarantees](#delivery-guarantees)).
Finished transactions and handled deliveries accumulate. Delete old ones
with `await state.prune(timedelta(days=7))`. The in-memory state bounds itself instead.

## Who a participant is

A participant is its **`name`**, not a process, a host or an address. Its state is kept
under the name, and the `lineage` of events names it. So replicas of a service share the
name, and scaling out, restarts, load balancers and changing addresses do not matter, as
long as the replicas share a [durable state](#durable-participant-state): the replica
that receives a request to compensate is rarely the one that acted.

That makes two rules, and sagaz guards each:

**A name stays.** A participant renamed while transactions are in flight would no longer
find its actions, nor recognise itself in a lineage. Tell it the names it had:

```python
ChoreographedSaga(name="billing", formerly=["payments"])
```

It compensates what it did under any of these names, and remembers the transactions it
compensated under them. New actions are recorded under the current name. Drop a former
name in a later deploy, once no transaction that started under it is still open.
Handled deliveries and deadlines are kept under the name of the moment: an event
redelivered across the rename may be handled again.

**A name belongs to one service.** Two services using one name would share their state
and be taken for each other.

- An engine refuses a second participant that answers to a name already registered
  (`SagaDefinitionError`).
- Across services, give each engine the `service` it runs in, the same for all its
  replicas:

  ```python
  engine = ChoreographyEngine(bus, service="billing")
  ```

  When it starts, the engine announces its participants on the bus
  (`choreography.participant`). An engine that hosts one of these names for another
  service logs an error, lists it in `engine.identity.conflicts`, and announces its own
  again, so both sides learn of it whichever started first. Replicas of one service do
  not conflict. The check is a report, not a lock: the engines keep running, and it
  only sees engines connected to the bus at the same time.

Names and lineages are what each participant declares: sagaz does not sign events.
Whoever can publish on the bus can publish a `choreography.compensate` or a
`choreography.pivoted`. Restrict who can publish with the broker's own access control.

## Tenants

A participant handles an event in the tenant the event names (`Event.tenant_id`). With
a tenant registry, it checks that tenant first, as an orchestrated saga does
([Multi-tenancy](orchestration/multi-tenancy.md#registry-and-quotas)):

```python
engine = ChoreographyEngine(bus, tenant_registry=registry)  # default: SagaConfig.tenant_registry
```

| Tenant | `begin()` | A delivered event |
|---|---|---|
| Not registered | Raises `TenantNotFoundError` | Not handled: the participant publishes `choreography.compensate` with the reason |
| Suspended | Raises `TenantSuspendedError` | Not handled, compensated the same way |
| Over `max_concurrent_sagas` | Raises `QuotaExceededError` | Waits for a slot |

- **Before anything else:** `begin()` checks the tenant before it claims the correlation
  id or publishes, so a refused call can be retried with the same id.
- **Compensation always runs:** compensation events are never refused nor queued, even
  for a tenant suspended meanwhile, so a transaction can always be undone.
- **What `max_concurrent_sagas` counts:** the tenant's transactions this process is
  handling at once. All the deliveries of one transaction in a process share one slot,
  so nested in-process handlers cannot deadlock. The slots are those of orchestrated
  sagas, so one quota covers both modes.
- **Caps:** `max_retries` and `max_step_duration_seconds` cap handlers and
  compensations, as they cap orchestrated steps.

Without a registry, an event runs for the tenant it names, with no quotas. A registry
checks that a tenant exists and may run; it does not authenticate the publisher. Who may
publish an event for a tenant is the bus's access control.

## Status of a transaction

`ChoreographyTracker` subscribes to every event and builds each transaction's status
from the events alone:

| Status | Meaning |
|---|---|
| `executing` | Events seen, no failure, no completion event yet |
| `stalled` | Executing, but no event for `stall_after` (reported only when the tracker has `stall_after`) |
| `completed` | A completion event was seen |
| `compensating` | A participant failed; not every participant that emitted events has reported compensation |
| `rolled_back` | Every participant that emitted events (other than the failed one) reported compensation |
| `partially_committed` | The same, after a [pivot](#pivots) completed: what led to the pivot stays done |
| `failed` | A compensation itself raised |

How each status is recorded on the saga log and counted in the reports, and how the
`choreography.pivoted` notice is classified there, is defined in the
[saga lifecycle reference](../reference/saga-lifecycle.md) (#673).

The status does not depend on the order events arrive in. The events are reported in
causal order: an event after the event that caused it, unrelated events in the order
they were recorded, never by the services' clocks. An event that arrives before its
cause is marked `cause_pending` until the cause arrives. `started_at` and `ended_at` are
the event times of the events that started and ended the transaction, not of the last
one to arrive ([time axes](../reference/time-axes.md)). Run **one** tracker (or one per
partition, see [Scaling the tracker](#scaling-the-tracker)) with a saga storage so that
other processes can read it:

```python
from sagaz.choreography import ChoreographyTracker

tracker = ChoreographyTracker(bus, storage=saga_storage, completion_events={"order.shipped"})
await tracker.start()
```

```bash
sagaz choreography status <correlation-id> --tenant acme --storage-url postgresql://...
sagaz choreography status <correlation-id> --events      # every event seen, causally
sagaz choreography status <correlation-id> --json
sagaz choreography list --status partially_committed --storage-url postgresql://...
```

The tracker folds each event into the status it already has, so a transaction's events
cost the same each, however many came before (#738):

- On the unified saga log it keeps, per transaction, the status folded so far and the
  last log entry it folded, and reads only from that entry on: one entry it has, and
  the new ones. If that entry is not there any more, or the transaction row is not the
  one it folded (a transaction recreated under the same id), it folds the transaction
  again from its first entry: a restart or a second tracker makes it slower once, never
  wrong. It keeps the 10 000 transactions it observed last this way.
- With a saga storage, the record keeps the latest 100 events, plus the ones that decide
  when the transaction started and ended (uncaused events, compensation orders and
  reports, pivot notices, completion events), and `event_count`, how many events it
  folded. The facts the status comes from (the failure, the compensations, the pivots,
  the participants) are kept whole, so the status never depends on the cap. Once events
  were dropped, none is marked `cause_pending` (a dropped cause cannot be told from one
  never seen), and `--events` lists the events kept. Records stored before are read as
  they are, and capped at their next event. A tracker without a store caps its
  in-memory statuses the same way (#739).

What a tracker keeps in memory is bounded too (#739). An ended transaction (`completed`,
`rolled_back`, `partially_committed` or `failed`) leaves memory `retention_grace` seconds
after the tracker saw it end, on its clock; while it holds more than `max_transactions`
transactions, the one that ended first leaves early (and, if the transactions that have
not ended are more than that alone, each one as it ends). Without a store, a transaction
that has not ended never leaves, nor one with an event being observed; on the log, the
least recently observed fold also leaves past the bound, whatever its status, since the
log still has it.

```python
tracker = ChoreographyTracker(bus, completion_events={"order.shipped"},
                              retention_grace=300,     # seconds, or a timedelta (the default)
                              max_transactions=10_000)  # the default
```

| The tracker | What leaves memory | An event of a transaction that left |
|---|---|---|
| On the unified saga log | The transaction's fold of the log (#738) | Folded again from the log: the same status, the same announcements |
| With a saga storage | Nothing: the record is read for each event | Folded into the record, as before |
| In memory | The whole status: `status()` returns `None` | Not folded. Logged as a warning; the transaction keeps the status it ended with and is never announced again |

Without a store, the tracker remembers how each of the last 100 000 transactions it
dropped ended, so a late event of one is never taken for a new transaction: no second
`on_saga_start`, `on_saga_complete` or `on_saga_failed` (so a correlation id is not
reused for a new transaction there). An event that would still have
changed the status, such as the compensation that answers a completion late for its
deadline (#817), is not folded after the grace: give a grace at least as long as the
participants' `allowed_lateness` plus their engines' `late_completion_hold`, or use a
store. On the log and in a store, `on_saga_start` is still announced once per transaction
for the last 10 000 transactions announced, eviction or not.
`sagaz_choreography_tracker_transactions` is the number of transactions held, summed
over the trackers of the process ([metrics reference](../reference/metrics.md#the-choreography-trackers-memory)).

`sagaz choreography list --status <status>` lists the transactions in a status, with the
participant whose failure started the compensation and when the transaction ended:
`partially_committed` ones failed after a [pivot](#pivots) and wait for a person. It reads
the tracker's records (`--storage-url`) or the unified saga log (`--saga-log-url`), one
tenant (`--tenant`) or every tenant (`--all-tenants`), a page at a time (`--limit`,
`--offset`), and prints a table or, with `--json`, a list.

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
| Redis Streams | each tracker reads with a consumer group of its own (`consumer_group=f"sagaz-tracker-{i}"`) through `PartitionedBus(bus, i, n)` | stream order: one consumer per group | fixed |
| RabbitMQ | each tracker consumes a queue of its own (`queue_name=f"sagaz.tracker.{i}"`, `prefetch_count=1`) through `PartitionedBus(bus, i, n)` | queue order: `prefetch_count=1` handles one message at a time | fixed |

A Redis consumer group shares its messages among its consumers in turn, not by key, so
two trackers in one group would each get some events of the same transaction. With a
group, or a queue, per tracker, every tracker reads every event and drops the others':
reading grows with the trackers, but the folds, the store writes and the listener calls
are shared out. Streams partitioned by key hash, and a RabbitMQ consistent-hash exchange,
would send each tracker only its share; they are not provided yet.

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
| The unified saga log (`saga_log=`) | **Safe**, also across rebalances. The status is a projection of the log, and the tracker moves the transaction row with a compare-and-set, recording a `TransactionStatusChanged` entry: of two trackers that fold the same change, the one whose write succeeds tells its listeners, and the other, refused with a `ConcurrencyError` or finding the row already moved, tells nobody. So `on_saga_complete` and `on_saga_failed` are announced at most once across trackers. `on_saga_start` is remembered per process: a transaction's first event redelivered to a new owner announces its start again |
| A saga storage (`storage=`) | Safe with fixed owners. On Kafka, during a rebalance two trackers can read and write the same record at once, and the last write wins: an event's fold can be lost, and an end announced twice |
| In memory (neither) | Fixed owners only. On Kafka, a moved partition's new owner knows nothing of its transactions: it folds them from the next event it receives, and announces their start again |

So on Kafka, keep the trackers' state in the unified saga log, or keep their number
fixed while they run.

## Diagram

`engine.to_mermaid()` draws the registered participants as a Mermaid flowchart, as
`to_mermaid()` does for an orchestrated saga. `to_mermaid_markdown()` wraps it in a
fenced block, and `choreography_mermaid(participants, completion_events=...)` draws
participants without an engine.

The graph has these nodes and edges:
- **Handling:** an edge from each event type to the participants that handle it, marked
  `compensable` when the participant can undo it.
- **Emitting:** an edge from a participant to each event type its handler declared it
  emits.
- **Completion:** completion events are final nodes.
- **Compensation:** `choreography.compensate` reaches every participant that can undo
  something (`show_compensation=False` hides it).

What a handler emits is only known at run time unless it is declared, with `emits=`:

```python
inventory.on("order.created", reserve, release, emits={"stock.reserved"})

@on_event("stock.reserved", emits={"order.completed"})
async def pay(self, event): ...
```

A handler without `emits=` is drawn with the note `emits undeclared on <event>`. Once
every handler declared what it emits, the events nobody emits are drawn as entry
points. A handler that emits a type it did not declare still publishes it, and the
participant logs a warning, because the diagram is then wrong.

```mermaid
flowchart LR
    e0((("order.completed"))):::completion
    e1(["order.created"]):::entry
    e2(["stock.reserved"]):::event
    p0["inventory"]:::participant
    p1["orders"]:::participant
    p2["payments"]:::participant
    e1 -->|"compensable"| p0
    p0 --> e2
    e2 --> p2
    p2 --> e0
    compensate(["choreography.compensate"]):::compensate
    compensate -.->|"undo order.created"| p0
    classDef participant fill:#e8f0fe,stroke:#4a6fa5,color:#1a2b4a
    classDef event fill:#f6f8fa,stroke:#8c959f,color:#24292f
    classDef entry fill:#e6f4ea,stroke:#2e7d32,color:#1b4d20
    classDef completion fill:#e6f4ea,stroke:#2e7d32,stroke-width:3px,color:#1b4d20
    classDef compensate fill:#fff4e5,stroke:#b26a00,color:#5c3700
    classDef undeclared stroke-dasharray:4 3
```

The diagram shows one engine's participants. A choreography spread across services is
drawn whole from its shared definition and map ([#626], [#627], in 2.7.0).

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
| `sagaz_choreography_events_total` | `participant`, `event_type`, `outcome` (`handled`, `failed`, `recovered`, `skipped`, `stopped`: [forward recovery](#forward-recovery-after-a-pivot), `duplicate`, `after_compensation`, `after_completion`, `late`: [late for an event-time deadline](#event-time-deadlines-and-allowed-lateness), `tenant_refused`) |
| `sagaz_choreography_arrival_delay_seconds` | `participant`, `event_type`, `outcome` (as above, without `duplicate`). Histogram of each delivery's `recorded_at − created_at`, observed once per delivery the participant acts on or refuses; a negative delay (clock skew) is observed as 0. See [Arrival delay](../reference/time-axes.md#arrival-delay) |
| `sagaz_choreography_arrivals_skewed_total` | `participant`, `source` (the publisher). Deliveries recorded before their event time: the publisher's clock is ahead |
| `sagaz_choreography_handler_seconds` | `participant`, `event_type` |
| `sagaz_choreography_compensations_total` | `participant`, `outcome` (`undone`, `failed`, `kept` by a pivot; `undone_late`, `failed_late`, `kept_late`: [a handler that completed after its compensation](#a-handler-still-running-when-its-transaction-is-compensated)) |
| `sagaz_choreography_events_without_lineage_total` | `participant`, `source` (the producer). Events delivered with a cause and no lineage leading to it: a producer older than 2.6.0, see [Pivots](#pivots) |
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

- **Order and exactly once.** Announcements run in the order the changes were
  observed, one listener call at a time, so a transaction's `on_saga_start` comes before
  its `on_saga_complete` or `on_saga_failed`. Each change is planned once, with the
  `ctx` it had then, so each transaction is still announced once per hook.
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

## A protocol shared by the participants

Each service configures its own engine, so what the participants must agree on (which
event types exist, who handles and emits each, who compensates, which events end a
transaction) is implicit. Declare it once, in a package every participating service
imports:

```python
from sagaz.choreography import Choreography, Role

checkout = Choreography(
    "checkout",
    version="1.2.0",
    completion_events={"order.completed"},
    roles={
        "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(handles={"stock.reserved": {"payment.done"}}),
    },
)
```

A role's name is the participant's `name=`. `Role.handles` maps each handled event type to
what its handler may emit (an empty set is a terminal handler), and `Role.emits` lists the
entry points. The definition is frozen, checked when it is built (`SagaDefinitionError`
naming the field), serializable with `to_dict()` / `from_dict()`, and identified by a
`digest` that is the same in every process.

The shared package can also ship **role scripts**: skeletons of the methods every service
playing a role implements, marked `@handles(event_type)` and `@compensates(event_type)`,
with the signature `(self, event: Event)`. A `Choreographer(checkout, scripts=[...])`
refuses a script whose handled or compensated types differ from its role, two scripts for
one role, and a script for an undeclared role. A script carries no routing between
participants, no local policy (retries, timeouts, state, listeners) and no business logic:
each service owns its implementation.

Engines do not read the definition yet: enforcing it at `register()` and `emit()` is
[#757], checking the graph (every event reachable, every transaction able to complete) is
[#756], and versioning is [#758]. The types, the checks, the serialized form and what is
protocol versus local policy are in
[The protocol of a choreography](../reference/choreography-protocol.md).

## Invalid input is refused

A mistake raises where it is written, with a message naming the parameter and the
value, instead of misbehaving later (#731):

- **Participants** raise `SagaDefinitionError`: an empty `name=`, a single string as
  `formerly=`; in `on()`, `@on_event` and `@compensate`, an empty event type, a handler
  or compensation that is not callable, a single string as `emits=` (write
  `emits=["stock.reserved"]`), a negative or boolean `max_retries`, or a
  `timeout_seconds` that is not positive.
- **Events** raise when they are made: an empty `event_type` (`ValueError`), `data`
  that is not a dict (`TypeError`), and a `tenant_id` that is not a valid tenant id
  (`InvalidTenantIdError`, the rule every tenant id follows). `begin()` refuses a
  `deadline` that is not a positive number of seconds or `timedelta`, before it
  claims the correlation id.
- **Options** raise `ValueError`: a single string as `completion_events` (engine and
  tracker); a `deadline_poll_interval`, `deadline_lease`, `relay_interval`,
  `default_timeout`, `delivery_lease` or `listener_timeout` that is not positive; a
  negative `default_max_retries`, `retry_backoff_base`, tracker `stall_after` or
  `listener_drain_timeout` or `retention_grace` (`stall_after=0` reports anything still
  executing as stalled; a backoff of 0 retries at once; `retention_grace=0` drops an
  ended transaction at once); a tracker `listener_queue_size` or `max_transactions` that
  is not an integer above 0, or a `listener_dispatch` other than `"inline"` and `"queued"`; an
  `InMemoryParticipantState` limit below 1; and a
  `RedisStreamsBusConfig` with a negative `block_timeout_ms` (0 blocks until a
  message arrives) or a `max_stream_length` or `read_count` below 1.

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
[#626]: https://github.com/brunolnetto/sagaz/issues/626
[#756]: https://github.com/brunolnetto/sagaz/issues/756
[#757]: https://github.com/brunolnetto/sagaz/issues/757
[#758]: https://github.com/brunolnetto/sagaz/issues/758
[#627]: https://github.com/brunolnetto/sagaz/issues/627
