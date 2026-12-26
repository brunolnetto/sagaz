# Run participants as services

This guide shows how to run each participant as its own FastAPI service, with its state
on a saga log. In production each participant usually has its own process and its own
saga log, in its own database. The services share a bus: Redis Streams, Kafka or
RabbitMQ.

## Keep the participant's state on a saga log

A participant remembers three things:

- the actions it may have to compensate;
- the transactions it finished or compensated;
- the deliveries it already handled.

By default this lives in the participant's memory. A participant that restarts then
forgets what to compensate, and may handle a redelivered event again. Replicas also do
not see each other's actions, so the replica that receives `choreography.compensate`
can only undo its own.

Give the engine a saga log to remove both limits:

```python
engine = ChoreographyEngine(bus, choreography=checkout,
                            saga_log="postgresql://...")   # or sqlite://<path>, redis://...
```

The engine then writes each published event to the log and to an outbox, in the same
database transaction as the state change. A crash can no longer lose the state change
or the event. `engine.relay` publishes the outbox every `relay_interval` seconds while
the engine runs. It publishes a transaction's events in the order they were written. To
publish at once, call `await engine.relay.relay()`.
[Choreography on the log](../state/unified-saga-log.md#choreography-on-the-log)
describes what the log records.

Who closes the log:

- The engine creates a log that you give as a URL, so `await engine.stop()` closes it.
  It closes the log last, after the deadline watcher, the late-completion holds and the
  relay.
- A store object belongs to you. The engine never closes it, so close it yourself once
  every engine that uses it has stopped.
- `stop()` is safe to call twice. An engine started again reopens its log.

`state=` still takes a `ParticipantState` object, or `memory://`. A
`SagaLogParticipantState` given there publishes through its log's outbox, which the
engine relays, as with `saga_log=`.

Every replica of a participant shares the log. The log separates tenants, with
row-level security in PostgreSQL. Two guarantees hold across replicas:

- Recording an action and ending its transaction are one guarded write. So an action is
  never recorded after compensation started.
- A delivery is reserved while its handler runs. A replica that receives a copy
  meanwhile drops it. See [Delivery and redelivery](#delivery-and-redelivery).

The in-memory state bounds itself. The log keeps everything until you prune it.

## Run the engine with a FastAPI app

`choreography_lifespan` runs the service's engine for the life of its FastAPI app:

```python
from fastapi import FastAPI

from sagaz.choreography import ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

bus = RedisStreamsEventBus(config)  # the bus every service shares
engine = ChoreographyEngine(bus, choreography=checkout, saga_log="postgresql://.../inventory")
engine.register(Inventory(name="inventory"))

app = FastAPI(lifespan=choreography_lifespan(engine, bus=bus))
```

On start-up it starts the bus, then a tracker if you pass one, then the engine. It stops
them in reverse order after the app stops taking requests.

Do not pass a bus that several engines of one process share. It belongs to whoever
created it. To keep an app's own lifespan, enter this one inside it:
`async with choreography_lifespan(engine, bus=bus)(app): yield`.

[Your first choreography](../tour/choreography.md) runs three participants this way,
with Docker Compose.

## Keep a participant's name

A participant is its **`name`**, not a process, a host or an address. Its state is kept
under the name, and the `lineage` of events names it. Replicas of a service share the
name. So scaling out, restarts, load balancers and changing addresses do not matter, as
long as the replicas share a durable state. The replica that receives a request to
compensate is rarely the one that acted.

Two rules follow, and sagaz guards each.

**A name stays.** A renamed participant would no longer find its actions, nor recognise
itself in a lineage. Tell it the names it had:

```python
ChoreographedSaga(name="billing", formerly=["payments"])
```

The participant then compensates what it did under any of these names. It remembers the
transactions it compensated under them. It records new actions under the current name.
Handled deliveries and deadlines are kept under the current name, so an event
redelivered across the rename may be handled again. Drop a former name in a later
deploy, once no transaction that started under it is still open.

**A name belongs to one service.** Two services that use one name would share their
state and be taken for each other:

- An engine refuses a second participant that answers to a registered name
  (`SagaDefinitionError`).
- Across services, give each engine the `service` it runs in. Use the same value for
  all its replicas:

  ```python
  engine = ChoreographyEngine(bus, service="billing")
  ```

  On start-up, the engine announces its participants on the bus
  (`choreography.participant`). Suppose another service's engine hosts one of these
  names. That engine logs an error, lists the name in `engine.identity.conflicts`, and
  announces its own participants again. So both sides learn of the conflict, whichever
  started first. Replicas of one service do not conflict.

The check is a report, not a lock. The engines keep running, and the check only sees
engines connected to the bus at the same time.

## Delivery and redelivery

Buses deliver at least once, so the engine deduplicates deliveries by `event_id`, per
participant:

- While a handler runs, its delivery is reserved, and a duplicate that arrives meanwhile
  is dropped.
- The delivery is done for good once the handler succeeded, or failed and the request
  to compensate was published. Every later copy is dropped.
- If the process dies in the handler, the reservation expires. The broker's redelivery
  is handled then.

A reservation lasts long enough for all the handler's attempts. Set it with
`ChoreographyEngine(delivery_lease=seconds)`; the default is in
[Choreography options](../../reference/choreography-options.md#engine-options). A
redelivery before the lease expires is dropped. So a broker that redelivers only once
may need a longer redelivery delay or a shorter lease.

Make handlers that call external systems idempotent anyway: a handler that died after
its external effect runs again. Without a durable state, deduplication holds only for
the life of the process.

Kafka and RabbitMQ redeliver what a dead consumer did not commit or acknowledge. A Redis
stream does not, so `RedisStreamsEventBus` takes such entries back itself. Keep
`claim_min_idle_ms` above the engine's delivery lease. A redelivery that arrives while
the crashed delivery is still reserved is dropped, and the bus then acknowledges it.
[Redis Streams redelivery](../../reference/choreography-options.md#redis-streams-redelivery)
lists the settings and what each one does.

[Execution guarantees](../../reference/execution-guarantees.md#ordering-per-choreography-bus)
says how each bus orders a transaction's events. A `choreography.compensate` that
overtakes a business event is handled correctly
([events after the end of a transaction](failures.md#events-after-the-end-of-a-transaction)).

## Prune handled deliveries

Each handled delivery is a `saga_delivery` row, so the table grows with the traffic.
`prune()` deletes the deliveries that finished before a cutoff, in the current tenant
scope. Run it for each tenant:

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

A redelivery of a pruned event is handled again, so keep deliveries longer than your
broker can redeliver. [Retention](../../reference/choreography-options.md#what-prune-deletes)
lists what `prune()` deletes and keeps. Pruning the rest of the log is in
[Saga log maintenance](../../operations/saga-log-maintenance.md#retention).
