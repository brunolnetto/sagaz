# Saga choreography

In a choreography there is no coordinator: each service reacts to events and publishes
its own, and a failure makes every service undo its part. How it compares with
orchestration (sagaz's `Saga`), and when to choose it, is in
[Orchestration and choreography](../concepts/orchestration-and-choreography.md#how-sagaz-applies-it).
Design: [ADR-029](../architecture/adr/adr-029-saga-choreography.md); issue #56.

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
engine = ChoreographyEngine(bus, choreography=checkout)
engine.register(Inventory())
await bus.start()
await engine.start()
```

`checkout` is the [`Choreography`](../reference/choreography-protocol.md) every service
shares: who handles what, who emits what, and the completion events that end a
transaction. Pass the same one to the tracker. Without one, an engine checks nothing and
no event completes a transaction: `completion_events=` went in 3.0 (#758).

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
participant state's handled deliveries, so it lasts as long as they do.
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

### Waiting for several events: joins

A participant that needs two events of one transaction, such as the order and its
payment, declares a join (#629). Its handler runs once, when all of them arrived, in any
order, with all of them:

```python
from sagaz.choreography import compensate, join_key, on_all

class Fulfilment(ChoreographedSaga):
    @on_all({"order.created", "payment.received"}, within=timedelta(hours=4))
    async def ship(self, events: dict[str, Event]) -> None:
        await self.emit("order.packed", {"order": events["order.created"].data["order"]})

    @compensate(join_key({"order.created", "payment.received"}))
    async def recall(self, event: Event) -> None:
        ...  # event.data maps each event type to its event's data

fulfilment.on_all({"order.created", "payment.received"}, ship, recall)  # without a subclass
```

- **Durable:** each contribution is kept in the participant state, as actions are, so a
  restart between the two events loses nothing. Every built-in state keeps them; a custom
  state must implement `actions()`, or `engine.register()` refuses the participant.
- **Once:** a duplicate counts once, and of two replicas on one state that receive the
  last events at the same time, one runs the handler. A process that dies while the
  handler runs leaves it to the redelivery of the event that completed the join, once its
  claim expired.
- **The window:** with `within`, the first contribution starts a deadline, on the
  participant's [deadline policy](#the-deadline-policy-per-transaction-and-per-engine).
  If the join is incomplete when it passes, the engine publishes `choreography.compensate`
  with `reason` `join incomplete` and `join` the join's name. A later contribution is
  ignored.
- **Tenants:** contributions are kept in their event's tenant: events of two tenants
  never join, even with the same correlation id.
- **Retries:** `max_retries`, `timeout_seconds`, `retry` and `emits` are `@on_event`'s.
- **One handler per event type:** an event type that feeds a join has no other handler,
  and feeds one join only.
- **In the protocol:** a blueprint declares it, `Role(joins=[{"order.created",
  "payment.received"}], compensates={join_key(...)})`; `register()` compares it with the
  participant's `@on_all`, and `check_graph()` reports a join that would wait forever
  ([joins in the protocol](../reference/choreography-protocol.md#the-graph), #1034).
- **Entry points:** two sources that each `begin()` the same correlation id on one state
  are refused (#562), unless a blueprint shows they converge on a join: then each begins
  it once ([convergent entry points](../reference/choreography-protocol.md#convergent-entry-points)).
  Without a blueprint, send the second as a plain event on the bus.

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
attempts, never more than 30 seconds apart (`ChoreographyEngine(retry_max_delay=)`). A
compensation's waits start at 0.5 s
(`ChoreographyEngine(compensation_backoff_base=)`), so its retries outlast a short
outage. Set them per handler, or for every handler on the engine:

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
timeout_seconds=, retry_backoff_base=, retry_max_delay=)` overrides the engine's
defaults.

**A retry policy (#1021).** A handler takes the [`RetryPolicy`](tour/retries-timeouts-deadlines.md)
of orchestrated steps: errors that are not retried, an error's own wait, a slow phase.

```python
@on_event("inventory.reserved", retry=RetryPolicy(max_retries=5, permanent=(CardDeclined,)))
async def charge(self, event: Event) -> None: ...

participant.on("inventory.reserved", charge, retry=RetryPolicy(max_retries=5))
```

- A `PermanentError`, an error of one of the policy's `permanent` types, or one with
  `retryable = False` fails the handler at once, and the transaction compensates.
- An error with a numeric `retry_after` (seconds) sets the next wait, never above the cap.
- After `fast_retries` retries, each wait is `slow_interval` seconds.
- The policy's `max_retries`, `base` and `max_delay` take precedence over the handler's
  and the engine's. A delivery stays reserved long enough for every wait at the cap.
- A handler without a policy still honours permanent errors and `retry_after` (since
  2.10).
- Each retry counts in `sagaz_choreography_handler_retries_total{participant, event_type}`.

**A handler that raised after its effect (#1021).** A handler that charged the card and
then timed out raised, so by default it is not compensated. `@compensate(..., when="started")`
(or `on(..., compensation_when="started")`) undoes it too, as an orchestrated
[`@compensate(when="started")`](tour/first-saga.md) does. Its compensation must cope with
an action that may not have happened, for instance by refunding only a charge it finds.

### Compensation

When a handler still raises after its retries, the engine publishes a `choreography.compensate` event with
the failing participant, the event it was handling and the reason. Every
participant receives it, runs its `@compensate` methods for the actions it
completed **in that transaction**, newest first, and reports with
`choreography.compensated`. The failed action itself is not compensated, because it
never completed.

An action counts as completed once its handler emits its result, or returns. The
choreography's completion events let participants forget a finished transaction. Each
participant also caps what it remembers (`max_tracked_transactions`, 10,000 by
default).

Once a participant has compensated a transaction, it ignores that transaction's
business events: they are counted with `outcome="after_compensation"` and logged, but
their handlers do not run (see
[Compensation is commutative](../concepts/orchestration-and-choreography.md#compensation-is-commutative)).

The same holds once a participant has received a completion event: later business
events of that transaction are counted with `outcome="after_completion"` and logged
with their event time and recording time, and their handlers do not run, since no
compensation will come to undo them (#816). A completion event itself is not refused,
and a redelivery is counted as a duplicate first. A `choreography.compensate` after a
completion still runs, and undoes nothing: the actions were forgotten. Before #816,
handlers ran after a completion; `ChoreographyEngine(..., act_after_completion=True)`
keeps that behaviour. Each participant remembers its last `max_tracked_transactions`
ended transactions in memory; the saga log keeps them (`prune()` does not delete them). See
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

Once a pivot handler completes, the participant publishes `choreography.pivoted`, whose
`lineage` names the pivot's ancestors; a later `choreography.compensate` keeps the pivot
and its ancestors, undoes everything else, and the transaction ends `partially_committed`.
The steps are in [Pivots in a choreography](../concepts/pivots.md#in-a-choreography).

In the order example, if shipping fails after `charge`: the stock stays reserved, the
payment stays captured, a label printed after the payment is cancelled, and the
transaction ends `partially_committed`, unless shipping recovers forward
([Forward recovery after a pivot](#forward-recovery-after-a-pivot)).

What to know:

- **The notice must arrive before the request to compensate.** Give the pivot's
  transaction a deadline that leaves it time to finish; why is in
  [the limitations of pivots](../concepts/pivots.md#limitations).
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
| `MANUAL_INTERVENTION` | The participant stops: it records the stop in its state, publishes the stop notice and compensates nothing |

`COMPENSATE_PIVOT`, a bare `RETRY_WITH_ALTERNATE`, a malformed tuple, another value, a
recovery handler that raises or times out, and `RETRY` past `max_retries` stop too, as
in orchestration.

A stop publishes `choreography.stopped`, with the error, the reason and the `stop_id`. The
tracker moves the transaction to `forward_recovery`, where it waits for a person, even if
another branch completes it, and the participant that owns the transaction's
[deadline](#deadlines) suspends it. `sagaz choreography list --status forward_recovery`
lists these transactions. The participant that stopped carries out a person's
[answer](#answering-a-stop).

- **Recovery is local policy.** A `Role` does not declare it. What the recovery handler
  emits follows the failed handler's rules: its `emits=`, and with `choreography=` its
  role (an undeclared type raises `ContractViolationError` in the recovery handler, which
  stops). A `SKIP` does not have to emit what the role expects of the handler.
- **The state must keep stops.** Every shipped state does; `register()` refuses a recovery
  handler on one that does not, and the engine warns about one in memory.
- **The delivery's lease covers the recovery retries.** A crash during them leaves the
  reservation to expire, and the redelivery starts again with a full budget. A redelivery
  of an event whose stop is open does not run the handler again.

#### Answering a stop

`sagaz choreography status <id>` shows the open stops of a transaction, each with its
error and its id. There are two answers:

```python
# Fix the cause, then run the stopped handler again, on the same event.
await engine.resume("order-1", stop_id, data_update={"carrier": "backup"},
                    resumed_by="ana", note="primary carrier down", wait=30)

# The work was done outside: do not run it, and emit what it would have emitted.
await engine.resume("order-1", stop_id, skip=True, emit=[("order.shipped", {})],
                    resumed_by="ana", wait=30)

# Or end the transaction, running nothing: "completed" or "partially_committed".
await engine.resolve("order-1", resolution="partially_committed", resolved_by="ana", wait=30)
```

The same from a shell, with the bus in the `SAGAZ_BUS_*` variables:

```bash
sagaz choreography resume order-1 <stop-id> --data '{"carrier": "backup"}' --by ana --bus redis
sagaz choreography resume order-1 <stop-id> --skip --emit order.shipped --by ana --bus redis
sagaz choreography resolve order-1 --resolution partially_committed --by ana --bus redis
```

- **It is a request.** The participant that stopped decides, wherever it runs, so it must
  be up. With `wait=`, the call returns its `choreography.resumed` or
  `choreography.resolved`, raises `NotAwaitingRecoveryError` if it refused (the stop was
  answered already, or the transaction was compensated), and `TimeoutError` if nothing
  came: the request stays on the bus and may still be carried out. Without `wait=`, the
  call returns the request once published.
- **The answer is not the outcome.** `choreography.resumed` says that the handler runs
  again. If it fails again, the recovery handler is asked again, and it may stop again,
  with a new stop id.
- **A resume answers one stop, a resolution every open one.**
- **Ask from a bus of your own.** An answer reaches one member of a consumer group, and a
  process that joins a service's group takes events from it. A process that only operates
  uses `create_event_bus("redis", observer=True)`, as the CLI does.

Who answered, and the note, are in the fact, and in the unified saga log if there is one.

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

### Redelivery on Redis Streams

Kafka and RabbitMQ redeliver what a dead consumer did not commit or acknowledge. A Redis
stream does not: an entry a consumer read and never acknowledged stays in the consumer
group's pending entries list. `RedisStreamsEventBus` takes such entries back (Redis 6.2
or later):

- Every `claim_interval_ms`, and when it starts, the bus takes the group's entries idle
  for `claim_min_idle_ms` or more (`XPENDING ... IDLE`, then `XCLAIM`) and handles them
  again. That covers a process restarted under the same `consumer_name` and a consumer
  that never comes back (a replica scaled down, a new consumer name).
- While it handles a batch, the bus resets the idle time of the entries it has not
  acknowledged yet, every `claim_interval_ms`, so another consumer never takes an entry
  from a slow but live handler, nor the rest of the batch waiting behind it.
- An entry delivered `max_deliveries` times without being acknowledged (it crashed the
  consumer each time) is not delivered again: it is copied to `dead_letter_stream` when
  set, with `dead_letter_stream`, `dead_letter_id` and `dead_letter_deliveries` fields,
  logged as an error, and acknowledged.

| `RedisStreamsBusConfig` | Default | Environment variable |
|---|---|---|
| `claim_min_idle_ms` | `600000` (10 minutes) | `SAGAZ_BUS_REDIS_CLAIM_MIN_IDLE_MS` |
| `claim_interval_ms` | `30000`, below `claim_min_idle_ms` | `SAGAZ_BUS_REDIS_CLAIM_INTERVAL_MS` |
| `max_deliveries` | `5` | `SAGAZ_BUS_REDIS_MAX_DELIVERIES` |
| `dead_letter_stream` | `None`: logged only | `SAGAZ_BUS_REDIS_DEAD_LETTER_STREAM` |

Keep `claim_min_idle_ms` above the engine's delivery lease (5 minutes with the default
retries and timeout, longer for a handler with more retries or a longer timeout, an hour
without a timeout; or `delivery_lease`). A redelivery that reaches the participant while
the crashed delivery is still reserved is dropped as a duplicate, and the bus then
acknowledges it, so it is not delivered again. Without a durable participant state the
reservation dies with the process, and a shorter `claim_min_idle_ms` only brings the
redelivery sooner. A redelivery of a delivery that finished (the process died between
the handler and the acknowledgement) is dropped: the handler runs once per participant.

How each bus orders a transaction's events is in
[Execution guarantees](../reference/execution-guarantees.md#ordering-per-choreography-bus).
Participants handle a `choreography.compensate` that overtakes a business event
correctly (see above).

## Deadlines

In orchestration, the coordinator times out a step. In choreography, nobody owns time
unless you give it an owner. Give a deadline to the participant that starts the
transaction:

```python
await orders.begin("order.created", data, deadline=30)   # seconds, or a timedelta
```

If none of the choreography's completion events arrives in time, that participant's engine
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

While a participant waits in [forward recovery](#forward-recovery-after-a-pivot), the
deadline is suspended: it cannot expire, whatever process checks it, restarts included.
Once every stop is resumed, it goes on with the time that was left at the stop, and a
resolution ends it.


### A participant that runs a saga

A participant whose work is an orchestrated saga declares it with `saga=` (#711):

```python
payments = ChoreographedSaga(name="payments").on(
    "stock.reserved", saga=PaymentSaga, emits={"payment.captured"},
    context=lambda event: {"total": event.data["total"]},  # default: event.data
)
```

The saga runs as a node: its pivot is announced when its pivot step completes, its
outcome is translated for the transaction (it stops for a person when the saga does,
and reports a compensation that failed inside), a redelivered event reads the stored
run, and a later compensation undoes it as far as its pivot allows. The contract, for a
saga inside another saga's step too, is in [A saga as a node](../concepts/nesting.md).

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
tracker = ChoreographyTracker(bus, saga_log=log, stall_after=300)
```

```bash
sagaz choreography status <correlation-id> --saga-log-url postgresql://... --stall-after 300
```

An executing transaction with no event for `stall_after` seconds is reported as
`stalled`. The status is computed when it is read and never stored.

Which clock each of these decisions uses (the publisher's event time, or the time a
store recorded the event) is defined in [time axes](../reference/time-axes.md), with
the late-event policy (#628).

## Durable participant state: the saga log

A participant remembers which of its actions it may have to compensate, the
transactions it finished or compensated, and the deliveries it already handled. By
default this lives in the participant's memory, so a participant that restarts forgets
what to compensate and may handle a redelivered event again. Replicas of a participant
also do not see each other's actions: the replica that receives
`choreography.compensate` can only undo its own.

Give the engine a saga log to remove both limits (ADR-041):

```python
engine = ChoreographyEngine(bus, choreography=checkout,
                            saga_log="postgresql://...")   # or sqlite://<path>, redis://...
```

Each published event is then written to the log and to an outbox in the same database
transaction as the state change, and `engine.relay` publishes the outbox, a
transaction's events in the order they were written (#920), every `relay_interval`
seconds while the engine runs (or call `await engine.relay.relay()`). A crash can no
longer lose the state change or the event. See
[Unified saga log](state/unified-saga-log.md#choreography-on-the-log). 3.0 removed the
SQLite and PostgreSQL participant states (`state="sqlite://..."`, `state="postgresql://..."`
raise `ValueError`); `sagaz migrate unify` moves their tables into the log
([Migrating to 3.0](../releases/migrating-to-3.0.md)).

A log given as a URL is created by the engine, so `await engine.stop()` closes it,
after the deadline watcher, the late-completion holds and the relay have stopped. A
store object belongs to you: the engine never closes it, so close it yourself once
every engine using it has stopped. Calling `stop()` twice is safe, and an engine
started again reopens its log. `state=` still takes a `ParticipantState` object (or
`memory://`); a `SagaLogParticipantState` given there publishes through its log's
outbox, which the engine relays, as with `saga_log=`.

Every replica of a participant (same `name`) shares the log, separated by tenant
(row-level security in PostgreSQL). Recording an action and ending its transaction are
one guarded write, so an action is never recorded after compensation started. A
delivery is reserved while its handler runs, so that a replica receiving a copy
meanwhile drops it; if the process crashes during the handler, the reservation expires
and the redelivery is handled (see [Delivery guarantees](#delivery-guarantees)). The
in-memory state bounds itself; the log keeps everything until you prune it.

### Retention of handled deliveries

Each handled delivery is a `saga_delivery` row, so the table grows with the traffic.
`prune()` deletes the deliveries finished before a cutoff, in the current tenant scope
(run it per tenant):

```python
from datetime import timedelta

from sagaz.choreography.state import SagaLogParticipantState
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.core.tenant import tenant_scope

state = SagaLogParticipantState(create_saga_log_store("postgresql://..."))
with tenant_scope("acme"):
    await state.prune(timedelta(days=7))                # every participant of the tenant
    await state.prune(timedelta(days=7), "inventory")   # one participant
await state.close()
```

- A redelivery of a pruned event is handled again, so keep deliveries longer than your
  broker can redeliver.
- A reserved delivery (its handler still running) is never deleted.
- Without a participant, it covers every reader of the log in the tenant: participants,
  `begin`'s correlation ids (a retried `begin` past the cutoff starts the transaction
  again), and a `ConsumerInbox` on the same log.
- It keeps the claim that ends a participant's part of a transaction once, so a later
  `choreography.compensate` never undoes the same actions twice.
- It deletes nothing else: transactions, activities (actions, markers, stops) and
  events are the log's history, which `sagaz saga show` and the analytics read. See
  [Saga log maintenance](../operations/saga-log-maintenance.md#retention).
- On Redis, only deliveries finished by 3.0 or later are found.

## A participant as a FastAPI service

In production each participant is usually its own service: one process, its own saga
log (its own database) and a bus shared with the other services (Redis Streams, Kafka or
RabbitMQ). `choreography_lifespan` runs the service's engine for the life of its FastAPI
app: it starts the bus (when passed), then a tracker (when passed), then the engine, and
stops them in reverse after the app stopped taking requests.

```python
from fastapi import FastAPI

from sagaz.choreography import ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

bus = RedisStreamsEventBus(config)  # the bus every service shares
engine = ChoreographyEngine(bus, choreography=checkout, saga_log="postgresql://.../inventory")
engine.register(Inventory(name="inventory"))

app = FastAPI(lifespan=choreography_lifespan(engine, bus=bus))
```

A bus that several engines of one process share is not passed: it belongs to whoever
created it. To keep an app's own lifespan, enter this one inside it:
`async with choreography_lifespan(engine, bus=bus)(app): yield`.

## Who a participant is

A participant is its **`name`**, not a process, a host or an address. Its state is kept
under the name, and the `lineage` of events names it. So replicas of a service share the
name, and scaling out, restarts, load balancers and changing addresses do not matter, as
long as the replicas share a [durable state](#durable-participant-state-the-saga-log): the replica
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
partition, see [Scaling the tracker](../operations/choreography.md#scaling-the-tracker)).
Without a store it keeps the statuses in its memory. On the saga log the participants
write (`saga_log=`, ADR-041), a status is a projection of the log, and every process
reads it there:

```python
from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store

log = create_saga_log_store("postgresql://...")  # the participants' saga log
tracker = ChoreographyTracker(bus, saga_log=log, choreography=checkout)
await tracker.start()
```

```bash
sagaz choreography status <correlation-id> --tenant acme --saga-log-url postgresql://...
sagaz choreography status <correlation-id> --saga-log-url ... --events  # every event, causally
sagaz choreography status <correlation-id> --saga-log-url ... --json
sagaz choreography list --status partially_committed --saga-log-url postgresql://...
```

On the log a participant's events go out through the log's outbox, which its engine's
relay publishes. The tracker reads the log, so it sees a status as soon as the log has
it, possibly before the bus carries the event.

3.0 removed `ChoreographyTracker(bus, storage=...)`, the saga records named
`choreography` it saved, `load_status` and `--storage-url` on `choreography status` and
`list`. A storage given to the tracker raises `ValueError`; `sagaz migrate unify` copies
the records onto the log ([migrating to 3.0](../releases/migrating-to-3.0.md)).

The tracker folds each event into the status it already has, so a transaction's events
cost the same each, however many came before (#738):

- On the unified saga log it keeps, per transaction, the status folded so far and the
  last log entry it folded, and reads only from that entry on: one entry it has, and
  the new ones. If that entry is not there any more, or the transaction row is not the
  one it folded (a transaction recreated under the same id), it folds the transaction
  again from its first entry: a restart or a second tracker makes it slower once, never
  wrong. It keeps the 10 000 transactions it observed last this way.
- In memory, a status keeps the latest 100 events, plus the ones that decide when the
  transaction started and ended (uncaused events, compensation orders and reports,
  pivot notices, completion events), and `event_count`, how many events it folded
  (#739). The facts the status comes from (the failure, the compensations, the pivots,
  the participants) are kept whole, so the status never depends on the cap. Once events
  were dropped, none is marked `cause_pending` (a dropped cause cannot be told from one
  never seen).

What a tracker keeps in memory is bounded too (#739). An ended transaction (`completed`,
`rolled_back`, `partially_committed` or `failed`) leaves memory `retention_grace` seconds
after the tracker saw it end, on its clock; while it holds more than `max_transactions`
transactions, the one that ended first leaves early (and, if the transactions that have
not ended are more than that alone, each one as it ends). Without a store, a transaction
that has not ended never leaves, nor one with an event being observed; on the log, the
least recently observed fold also leaves past the bound, whatever its status, since the
log still has it.

```python
tracker = ChoreographyTracker(bus, choreography=checkout,
                              retention_grace=300,     # seconds, or a timedelta (the default)
                              max_transactions=10_000)  # the default
```

| The tracker | What leaves memory | An event of a transaction that left |
|---|---|---|
| On the unified saga log (the participants', or its own with `records_events=True`) | The transaction's fold of the log (#738) | Folded again from the log (recorded first on its own log): the same status, the same announcements |
| In memory | The whole status: `status()` returns `None` | Not folded. Logged as a warning; the transaction keeps the status it ended with and is never announced again |

Without a store, the tracker remembers how each of the last 100 000 transactions it
dropped ended, so a late event of one is never taken for a new transaction: no second
`on_saga_start`, `on_saga_complete` or `on_saga_failed` (so a correlation id is not
reused for a new transaction there). An event that would still have
changed the status, such as the compensation that answers a completion late for its
deadline (#817), is not folded after the grace: give a grace at least as long as the
participants' `allowed_lateness` plus their engines' `late_completion_hold`, or use the
saga log. On the log, `on_saga_start` is still announced once per transaction
for the last 10 000 transactions announced, eviction or not.
`sagaz_choreography_tracker_transactions` is the number of transactions held, summed
over the trackers of the process ([metrics reference](../reference/metrics.md#the-choreography-trackers-memory)).

`sagaz choreography list --status <status>` lists the transactions in a status, with the
participant whose failure started the compensation and when the transaction ended:
`partially_committed` ones failed after a [pivot](#pivots) and wait for a person. It reads
the saga log (`--saga-log-url`), one tenant (`--tenant`) or every tenant (`--all-tenants`), a page at a time (`--limit`,
`--offset`), and prints a table or, with `--json`, a list.

Scaling the tracker across processes is in
[Running choreography](../operations/choreography.md#scaling-the-tracker).

### A tracker with a saga log of its own

When the participants run as separate services, each with its saga log in its own
database, no log holds a whole transaction. The tracker is then a service of its own
on the shared bus, and it records what it observes on a saga log of its own
(`records_events=True`, #630):

```python
log = create_saga_log_store("postgresql://.../tracker")  # written by the tracker only
tracker = ChoreographyTracker(bus, saga_log=log, records_events=True, choreography=checkout)
await tracker.start()
```

For each event it observes, the tracker writes, in one write, the transaction row the
first time (`flow` is the type of the first event it saw, `initiator` that event's
source, `context` is `{"recorded_by": "choreography_tracker"}`), and the event itself,
the same log entry a participant writes. A redelivered event is written once (the log
holds it already). Then it records the status as on the participants' log. So the
statuses survive a restart, and `status_from_log` and `sagaz choreography status`/`list
--saga-log-url` read them from any process. The statuses are those an in-memory
tracker gives for the same events: the same fold. An event that arrives after its
transaction left the tracker's memory is recorded and folded, as on the participants'
log (the table below).

The option says which case the tracker is in; nothing guesses it from the log:

- Without it (the default), the participants record on the log and the tracker writes
  only status changes. A transaction they did not record is not reported: given a log
  of its own without the option, the tracker reports nothing.
- With it, the tracker records only the transactions whose row it wrote (the `context`
  above). A transaction whose row a participant wrote, or whose events a participant
  logged, is left to them, so the option on a log the participants share writes no
  event twice. It would only record transactions that no participant records there.

Run one tracker per log. Two trackers on one log still write each event once: every
write of an event also moves the row's version, so of two writes based on the same
row one fails (`ConcurrencyError`, nothing applied), and that tracker reads the row
again and finds the event there. The participants keep their own logs for their state
and outbox ([Durable participant state](#durable-participant-state-the-saga-log)).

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
drawn whole from its shared definition and map ([#626], in 2.7.0; [#627], planned for 2.10.0).

Analytics, metrics, tracing, listeners and performance figures are in
[Running choreography](../operations/choreography.md).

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

An engine built with `ChoreographyEngine(bus, choreography=checkout)` enforces each role
at `register()` and `emit()` ([#757],
[Enforcing the roles](../reference/choreography-protocol.md#enforcing-the-roles)).
`checkout.check_graph()` and `checkout.validate()` check the graph on demand: every
handled event produced, every transaction able to complete ([#756],
[Checking the graph](../reference/choreography-protocol.md#checking-the-graph)). Two
releases are compared with `release_diff()` and `check_release()`, and the engine stamps
the events it publishes ([#758], [Versioning](../reference/choreography-protocol.md#versioning)).
The types, the checks, the serialized form and what is protocol versus local policy are in
[The protocol of a choreography](../reference/choreography-protocol.md).

## The map across services

The participants of a choreography run in different services, so no single engine sees
all of them ([#627]). Each engine can publish what it runs to a registry that every service
shares, the **registered** view of the map ([#751], [#752]):

```python
from sagaz.choreography import ChoreographyEngine, StorageManifestRegistry

registry = StorageManifestRegistry(saga_storage, heartbeat=30, ttl=90)
engine = ChoreographyEngine(bus, choreography=checkout, service="stock", registry=registry)
```

- **A manifest per participant and instance:** the choreography, the participant, its
  service and instance, the event types it handles and what each emits, its entry
  points, compensations, pivots and joins, and the sagaz and definition versions
  (`definition_version`, `definition_digest`).
- **Where they live:** `StorageManifestRegistry` keeps them as reserved records of a
  `SagaStorage` (memory, SQLite, PostgreSQL, Redis) under
  `__sagaz_choreography__:<name>`, in the default tenant's partition, as the tenant
  registry does; every process with the storage reads them. `InMemoryManifestRegistry`
  keeps them in one process.
- **The lifecycle:** `start()` publishes them; every `heartbeat` seconds the engine
  refreshes them, publishes participants registered since and withdraws those
  unregistered; `stop()` withdraws them. An instance that dies without stopping leaves
  the map once `ttl` (more than `heartbeat`) passed: `registry.manifests(name)` lists live
  ones, `registry.prune(name)` deletes the expired. A failed refresh is logged and retried
  at the next beat: the map never stands in a handler's way.
- **Rolling deployments:** two instances of one participant on different definition
  versions are both listed, each with its version and digest.
- **Required:** `choreography=` (its name names the map) and `service=`; `instance=`
  defaults to the host, the pid and a random suffix.

A `ChoreographyTracker(..., choreography=checkout, registry=registry)` publishes the
edges it saw, `participant: handled -> emitted` (an entry point has no handled type), the
**observed** view. The engines publish their definition too, so the **declared** view is
there without the shared package ([#753]):

```python
from sagaz.choreography.map import load_map

found = await load_map(registry, "checkout")   # or load_map(registry, "checkout", checkout)
found.declared, found.registered, found.observed  # MapView: participants and edges
found.cycles()   # per view: events that lead back to themselves, across services
found.drift()    # where the views differ
```

- **Cycles across services:** a cycle is usually closed by participants of different
  services, so no engine sees it alone. Each engine checks the registered map when it
  starts: one whose manifests close a cycle logs an error (`engine.manifests.cycles`),
  or, with `registry=...(on_cycle="refuse")`, withdraws them and raises
  `SagaDefinitionError`. `found.cycles()` checks every view.
- **Drift** (`sagaz.choreography.map.DRIFT_KINDS`): a declared role no instance registered
  (`unregistered_role`), a registered participant that plays no role
  (`undeclared_participant`), handlers or emissions that differ from the role
  (`handler_differs`, `emission_differs`), one definition version with two digests
  (`digest_mismatch`, a defect), instances on another version than the declared one or on
  several at once (`version_differs`, `version_overlap`: a rollout), and observed edges
  nobody declared or from an unregistered participant (`undeclared_edge`,
  `unregistered_edge`).
- **Freshness:** each instance carries its last heartbeat (`age_seconds` in
  `to_dict()`), each observed edge its count and when it was last seen.
- **Where to see it** ([#754]): `sagaz choreography map checkout --storage-url URL`
  (`--view`, `--format text|json|mermaid`, `--definition file.json|module:attr`), the
  monitor's `GET /api/v1/choreographies/checkout/map` (`?format=mermaid&view=observed`),
  and `view.to_mermaid()`.

## Signed events

Whoever can publish on a shared bus can otherwise publish a `choreography.compensate`
that undoes a transaction, or events in another participant's name ([#672]). With
`signing=`, each participant has an Ed25519 key, and every engine verifies what its
participants receive (`pip install 'sagaz[signing]'`):

```python
from sagaz.choreography.signing import KeyRing, ParticipantKey, Signing

key = ParticipantKey.from_private_bytes("inventory", "inv-2026-12", secret_bytes)
trusted = KeyRing([orders_public, inventory_public, payments_public])  # PublicKey each
engine = ChoreographyEngine(bus, signing=Signing([key], trusted, verify="enforce"))
```

- **What is signed** ([#724]): every field of the envelope but `trace_context` and
  `recorded_at`, the lineage and `source` included, as canonical JSON behind a domain
  prefix (`sagaz.choreography.signing.canonical_bytes`). The signature travels in the
  envelope's `signature` field, on every bus and in the schema registry's envelope
  (optional, null by default); an unsigned event's envelope is unchanged.
- **Who signs** ([#726]): the engine, with the key of the event's `source`, right before
  it reaches the bus or the outbox relay: what a participant emits or begins, and the
  control events the engine publishes for it (a compensation request or report, a pivot,
  a deadline's compensation).
- **Keys** ([#725]): a `KeyRing` trusts public keys by participant and key id. Several
  keys of one participant are valid at once, so a rotation overlaps; `ring.revoke(key_id)`
  refuses one for good. With `registry=`, each manifest carries its participant's public
  key, and `KeyRing.from_manifests(await registry.manifests("checkout"))` builds a ring from
  the map: trust then follows who can write the registry's storage.
- **Verifying** ([#727]): before a delivery is claimed. `verify="report"` (the default)
  logs and counts an event that fails, and handles it: deploy it first, service by
  service. `"enforce"` refuses it: not handled, not claimed. `scope="control"` (the
  default) checks the events that decide a transaction's fate (`choreography.compensate`,
  `.pivoted`, `.compensated`, `.participant`); `"all"` every event. Failures count in
  `sagaz_choreography_events_unverified_total` with a `reason`.
- **Out of scope:** a participant that lies about its own lineage, and confidentiality:
  events are signed, not encrypted. An event a business payload type does not round-trip
  through (a schema that turns an integer into a float) fails verification.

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
- **Options** raise `ValueError`: a `deadline_poll_interval`, `deadline_lease`, `relay_interval`,
  `default_timeout`, `delivery_lease` or `listener_timeout` that is not positive; a
  negative `default_max_retries`, `retry_backoff_base`, tracker `stall_after` or
  `listener_drain_timeout` or `retention_grace` (`stall_after=0` reports anything still
  executing as stalled; a backoff of 0 retries at once; `retention_grace=0` drops an
  ended transaction at once); a tracker `listener_queue_size` or `max_transactions` that
  is not an integer above 0, or a `listener_dispatch` other than `"inline"` and `"queued"`; an
  `InMemoryParticipantState` limit below 1; and a
  `RedisStreamsBusConfig` with a negative `block_timeout_ms` (0 blocks until a
  message arrives), a `max_stream_length`, `read_count`, `claim_min_idle_ms`,
  `claim_interval_ms` or `max_deliveries` below 1, or a `claim_interval_ms` that is not
  below `claim_min_idle_ms`.

[#626]: https://github.com/brunolnetto/sagaz/issues/626
[#756]: https://github.com/brunolnetto/sagaz/issues/756
[#757]: https://github.com/brunolnetto/sagaz/issues/757
[#758]: https://github.com/brunolnetto/sagaz/issues/758
[#627]: https://github.com/brunolnetto/sagaz/issues/627
[#751]: https://github.com/brunolnetto/sagaz/issues/751
[#752]: https://github.com/brunolnetto/sagaz/issues/752
[#753]: https://github.com/brunolnetto/sagaz/issues/753
[#754]: https://github.com/brunolnetto/sagaz/issues/754
[#672]: https://github.com/brunolnetto/sagaz/issues/672
[#724]: https://github.com/brunolnetto/sagaz/issues/724
[#725]: https://github.com/brunolnetto/sagaz/issues/725
[#726]: https://github.com/brunolnetto/sagaz/issues/726
[#727]: https://github.com/brunolnetto/sagaz/issues/727
