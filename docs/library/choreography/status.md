# Follow transactions

This guide shows how to see where each transaction stands, how to draw a choreography,
and how to map one that runs across services. No participant sees a whole transaction,
so one component does: the tracker.

## Run a tracker

`ChoreographyTracker` subscribes to every event and builds each transaction's status
from the events alone. Run it on the saga log that the participants write, with the
same choreography:

```python
from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store

log = create_saga_log_store("postgresql://...")  # the participants' saga log
tracker = ChoreographyTracker(bus, saga_log=log, choreography=checkout)
await tracker.start()
```

On the log, a status is a projection of the log, and every process reads it there. The
tracker sees a status as soon as the log has it, possibly before the bus carries the
event. Without a store, the tracker keeps the statuses in its memory.

Run **one** tracker, or one per partition of correlation ids:
[Scaling the tracker](../../operations/choreography.md#scaling-the-tracker) shows how.

## Read a status

A transaction is `executing`, `stalled`, `completed`, `compensating`, `rolled_back`,
`partially_committed`, `forward_recovery` or `failed`.
[Transaction statuses](../../reference/choreography-options.md#transaction-statuses)
defines each one.

Read them from a shell:

```bash
sagaz choreography status <correlation-id> --tenant acme --saga-log-url postgresql://...
sagaz choreography status <correlation-id> --saga-log-url ... --events  # every event, causally
sagaz choreography status <correlation-id> --saga-log-url ... --json
sagaz choreography list --status partially_committed --saga-log-url postgresql://...
```

`sagaz choreography list --status <status>` lists the transactions in a status. Each row
names the participant whose failure started the compensation, and when the transaction
ended. For example, `partially_committed` transactions failed after a
[pivot](pivots.md) and wait for a person. The command reads the saga log
(`--saga-log-url`), and takes these options:

- `--tenant` for one tenant, or `--all-tenants`;
- `--limit` and `--offset` to read a page at a time;
- `--json` to print a list instead of a table.

What a status tells you:

- **The arrival order does not change it.** The status comes from the facts seen: a
  failure, the compensations, the completion.
- **Events are listed in causal order.** An event comes after the event that caused
  it. Unrelated events keep the order they were recorded in, never the services'
  clocks. An event that arrives before its cause is marked `cause_pending` until the
  cause arrives.
- **`started_at` and `ended_at`** are the event times of the events that started and
  ended the transaction, not of the last one to arrive.

[Time axes](../../reference/time-axes.md#in-the-tracker) defines the order and the
times. [Saga lifecycle](../../reference/saga-lifecycle.md) defines how each status is
recorded on the saga log and counted in the reports.

## Run the tracker as a service with its own log

When each participant keeps its saga log in its own database, no log holds a whole
transaction. Run the tracker as a service of its own on the shared bus. It records what
it observes on a saga log of its own, with `records_events=True`:

```python
log = create_saga_log_store("postgresql://.../tracker")  # written by the tracker only
tracker = ChoreographyTracker(bus, saga_log=log, records_events=True, choreography=checkout)
await tracker.start()
```

For each event it observes, the tracker writes, in one write:

- the transaction row, the first time. `flow` is the type of the first event it saw,
  `initiator` that event's source, and `context` is `{"recorded_by": "choreography_tracker"}`;
- the event itself, the same log entry a participant writes. A redelivered event is
  written once.

Then it records the status as on the participants' log. So the statuses survive a
restart, and `status_from_log` and `sagaz choreography status --saga-log-url` read them
from any process. They are the statuses an in-memory tracker gives for the same events.

The option says which case the tracker is in. Nothing guesses it from the log:

- **Without it**, the participants record on the log, and the tracker writes only status
  changes. It does not report a transaction they did not record. So a tracker given a
  log of its own without the option reports nothing.
- **With it**, the tracker records only the transactions whose row it wrote, as the
  `context` above marks them. It leaves a transaction to the participants when they
  wrote its row or logged its events. So the option never writes an event twice on a
  log the participants share.

Run one tracker per log. Two trackers on one log still write each event once. Every
write of an event moves the row's version. Of two writes based on the same row, one
fails with `ConcurrencyError` and applies nothing. That tracker reads the row again and
finds the event there.

[Your first choreography](../tour/choreography.md) runs a tracker this way.

## Bound the tracker's memory

A tracker folds each event into the status it already has, so each event costs the same
however many came before. It also bounds what it keeps in memory:

```python
tracker = ChoreographyTracker(bus, choreography=checkout,
                              retention_grace=300,     # seconds, or a timedelta (the default)
                              max_transactions=10_000)  # the default
```

An ended transaction leaves memory `retention_grace` seconds after the tracker saw it
end. Past `max_transactions`, the transaction that ended first leaves early. A tracker
on the saga log reads a transaction back from the log when a later event arrives. A
tracker without a store does not: it ignores later events of a transaction that left.

Without a store, give a grace at least as long as the participants' `allowed_lateness`
plus their engines' `late_completion_hold`. Otherwise the compensation that answers a
late completion is ignored. Or use the saga log.
[Tracker memory](../../reference/choreography-options.md#tracker-memory) lists what
stays and what leaves.

## Draw the choreography

`engine.to_mermaid()` draws the registered participants as a Mermaid flowchart, as
`to_mermaid()` does for an orchestrated saga. `to_mermaid_markdown()` wraps it in a
fenced block. `choreography_mermaid(participants, completion_events=...)` draws
participants without an engine.

The graph has these nodes and edges:

- **Handling:** an edge from each event type to the participants that handle it. The
  edge is marked `compensable` when the participant can undo it.
- **Emitting:** an edge from a participant to each event type that its handler declares.
- **Completion:** completion events are final nodes.
- **Compensation:** `choreography.compensate` reaches every participant that can undo
  something. `show_compensation=False` hides it.

The diagram knows what a handler emits only if the handler declares it, with `emits=`:

```python
inventory.on("order.created", reserve, release, emits={"stock.reserved"})

@on_event("stock.reserved", emits={"order.completed"})
async def pay(self, event): ...
```

A handler without `emits=` is drawn with the note `emits undeclared on <event>`. Once
every handler declares what it emits, the events that nobody emits are drawn as entry
points. A handler that emits a type it did not declare still publishes it. The
participant then logs a warning, because the diagram is wrong.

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

This diagram shows one engine's participants. To draw a choreography that spans
services, use its [shared protocol](protocol.md) and the map below.

## Map a choreography across services

The participants of a choreography run in different services, so no single engine sees
all of them. Each engine can publish what it runs to a registry that every service
shares. This is the **registered** view of the map:

```python
from sagaz.choreography import ChoreographyEngine, StorageManifestRegistry

registry = StorageManifestRegistry(saga_storage, heartbeat=30, ttl=90)
engine = ChoreographyEngine(bus, choreography=checkout, service="stock", registry=registry)
```

The engine needs `choreography=`, whose name names the map, and `service=`. `instance=`
defaults to the host, the pid and a random suffix. The engine publishes one manifest per
participant and instance:

- `start()` publishes the manifests.
- Every `heartbeat` seconds, the engine refreshes them, publishes participants
  registered since, and withdraws those unregistered.
- `stop()` withdraws them.
- An instance that dies without stopping leaves the map once `ttl` has passed.
  `registry.prune(name)` deletes the expired manifests.

A failed refresh is logged and retried at the next beat: the map never stands in a
handler's way. During a rolling deployment, the map lists both definition versions of a
participant, each with its version and digest.
[The map](../../reference/choreography-options.md#the-map) lists what a manifest holds
and where the registries keep it.

A tracker with `registry=` publishes the edges it saw, the **observed** view. The
engines publish their definition too, so the **declared** view needs no shared
package. Load the three views and compare them:

```python
from sagaz.choreography.map import load_map

found = await load_map(registry, "checkout")   # or load_map(registry, "checkout", checkout)
found.declared, found.registered, found.observed  # MapView: participants and edges
found.cycles()   # per view: events that lead back to themselves, across services
found.drift()    # where the views differ
```

- **Cycles across services.** Participants of different services usually close a
  cycle together, so no engine sees it alone. Each engine checks the registered map
  when it starts. If its manifests close a cycle, it logs an error and lists the cycle
  in `engine.manifests.cycles`. With `registry=...(on_cycle="refuse")`, it withdraws its
  manifests and raises `SagaDefinitionError` instead.
- **Drift.** `found.drift()` reports where the views differ, such as a declared role
  that no instance registered. [Drift kinds](../../reference/choreography-options.md#drift-kinds)
  lists each one.
- **Freshness.** Each instance carries its last heartbeat, `age_seconds` in
  `to_dict()`. Each observed edge carries its count and when it was last seen.

See the map in any of these places:

- `sagaz choreography map checkout --storage-url URL`, with `--view`,
  `--format text|json|mermaid` and `--definition file.json|module:attr`;
- the monitor's `GET /api/v1/choreographies/checkout/map`, with
  `?format=mermaid&view=observed`;
- `view.to_mermaid()`.
