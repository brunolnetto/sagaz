# Orchestration and choreography

A saga can be coordinated in two ways. This page collects what the documentation says
about the two styles and how Sagaz implements each; how to write either is in the
[library](../library/index.md).

## The established idea

In **orchestration**, one coordinator runs the steps and, on
failure, the compensations. In **choreography**, there is no coordinator: each
service reacts to events and publishes its own, and a failure makes every service
undo its part.

The literature on sagas (Garcia-Molina & Salem; McCaffrey's "distributed sagas")
places the unity of a saga in a durable **saga log**, not in a process. Orchestration
and choreography differ in who decides the next step, not in what must be recorded.

## How Sagaz applies it

| | Orchestration (`Saga`) | Choreography (`ChoreographedSaga`) |
|---|---|---|
| Control flow | One place defines the order of steps | Emerges from which service reacts to which event |
| Coupling | The orchestrator knows every service | Services only know event types |
| Failure handling | The orchestrator runs compensations in reverse | Each service undoes its own actions when told to compensate |
| Visibility | The saga's state is one record | Reconstructed from events by a tracker |
| Adding a step | Change the saga definition | Add a service subscribed to an event |
| Good fit | A workflow owned by one team; strict ordering; easy reasoning | Independent services owned by different teams; high fan-out; loose coupling |
| Waiting for a person or a webhook | A step that waits holds its run open, and is lost with the process | Nothing runs while the transaction waits; its deadline undoes it if no answer comes |

Start with orchestration. Choreography pays off when no single team should own the
whole flow, but it is harder to follow, so use the tracker. It is also the one to choose
when the saga must wait for minutes or days: see
[Waiting for a person or a webhook](../library/waiting-for-a-person.md).

### Compensation is commutative

Once a participant has compensated a transaction, it ignores that transaction's
business events: they are counted with `outcome="after_compensation"` and logged, but
their handlers do not run. A late event can come from another partition, a
redelivery or a slow producer. Without this rule it would perform an action that
nothing will undo. With it, compensating before or after an event leads to the same
state: compensation is commutative, as distributed sagas require.

### The contract between participants

In a choreography each service runs its own `ChoreographyEngine`, so the contract between
participants is implicit: when a setting that other participants depend on differs, the
transaction breaks and nothing reports it.

The line between the two decides what goes into a `Choreography`:

| Layer | What | Varies per participant? |
|---|---|---|
| **Protocol** | The envelope (correlation id, tenant, causation, `trace_context`), dedup by `event_id`, `choreography.compensate` / `compensated`, which events end a transaction, which event types exist and who handles them | **No**: the library applies it, or reads it from the shared definition |
| **Local policy** | Retries, timeouts, the state backend, step listeners | Yes: it only affects that participant |
| **Global observation** | A transaction's status, saga-level listener hooks, `stalled` | Owned by one component, the tracker, derived from the protocol alone |

If a setting can break another participant, or the view of the whole, when it differs, it
is protocol. A `Choreography` holds the part of the protocol that a choreography chooses:
its event types, its roles and its completion events. The envelope, deduplication and the
control events are the same for every choreography, so the library applies them and they
are not declared. Nothing of local policy, and no key (#672), is part of it.

The full protocol, and what an engine bound to it enforces, is in
[The protocol of a choreography](../reference/choreography-protocol.md).

## Limitations

- **No atomic "record and publish" in choreography.** A participant updates its state
  and publishes an event in two steps. A crash in between loses one of them.

This holds for the classic participant state; on the
[unified saga log](../library/state/unified-saga-log.md#choreography-on-the-log) one
database transaction records the action and queues the event.

## Literature

- Garcia-Molina & Salem, *Sagas* (1987); C. McCaffrey, *Distributed Sagas* (2015/2017).
- C. Richardson, [Microservices Patterns: Saga](https://microservices.io/patterns/data/saga.html).
