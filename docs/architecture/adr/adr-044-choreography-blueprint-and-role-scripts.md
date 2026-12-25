# ADR-044: Choreography blueprint and role scripts (the Choreographer)

## Status

**Accepted** | Date: 2026-12-08 | Accepted: 2026-12-16 (delivered by epic #626) | Implemented: v2.7.0

> **3.0.0 (2026-12):** `completion_events=` on `ChoreographyEngine`, `ChoreographyTracker`
> and `PartitionedTrackers`, deprecated in 2.7.0 as section 5 planned, was removed (#758).
> The completion events are declared only in the `Choreography` and reach engines and
> trackers through `choreography=`; without one, no event completes a transaction. Current
> guide: [A protocol shared by the participants](../../library/choreography.md#a-protocol-shared-by-the-participants).

Extends [ADR-029](adr-029-saga-choreography.md). Design input for the epic #626 (children
#755 to #758), and a dependency of #627 (map across services) and #672 (signed events).

Decisions confirmed by the owner on 2026-12-08: role scripts are skeletons without business
logic (option a), every event carries the choreography name and version (the event stamp,
section 4), a script method receives the `Event`, and removing a `formerly` entry is a
**major** change. The remaining answers to the former open questions (payload schemas, one
version per engine, `Role.formerly`, a method that returns `None`) were adopted on the same
date and are recorded in the sections below.

> The number 044 is the next free one on `develop` (ADR-043 is the latest). Renumber it if
> another branch took it.

## Context

In a choreography each service configures its own `ChoreographyEngine`, so the contract
between participants is implicit (#626). Two things already break when engines disagree:
`completion_events` is per engine and per tracker, and nothing checks that the event types
participants emit and handle agree.

#626 proposes a `Choreography` definition with a `Role` per participant, "importable by
every service (for example from a shared package)". It leaves two things open:

1. **Versioning.** Participants deploy independently, so two versions of the definition run
   side by side for a while.
2. **Publishing** the definition for services that do not use sagaz (for example as
   AsyncAPI).

It also says nothing about the code that every participant of a role repeats in the same
shape. The `Dispatcher` already centralizes the protocol mechanics (deduplication with a
lease, retries, the compensation ledger, pivots, lineage, tenancy, metrics). What remains
per participant is wiring: which event type a method handles, which it compensates, which
result event it emits, and checking that against the agreed contract.

Two neighbouring epics depend on the same shared object:

- **#627** needs a *declared* view of the map. It is "the shared `Choreography` definition
  (#626), checked in CI, before deploying".
- **#672** says the broker ACL tells who may publish, "not which event types nor in whose
  name", and that the participants' public keys are published in the map of #626. It is
  blocked by #626.

## Decision

### 1. The Choreographer is a library artifact, not a process

A `Choreographer` is an object exported by a package that every participating service
imports. It holds:

- a **blueprint**: one `Choreography` (the data of #626), and
- the **role scripts**: one `RoleScript` class per role.

It runs nowhere. There is no service to query at run time, so it adds no coordinator and no
single point of failure. Control flow still emerges from events (ADR-029). This is a
library that centralizes *knowledge* (the contract), never *decisions* (which step runs
next).

The data types keep the names of #626 (`Choreography`, `Role`) so that the epic does not
have to be renamed. `Choreographer` is the thin container that ships them together.

### 2. The blueprint is data

`Choreography` and `Role` are frozen and serializable.

```python
checkout = Choreography(
    "checkout",
    version="1.2.0",
    completion_events={"order.completed"},
    roles={
        "orders": Role(emits={"order.created"},  # entry point: not a reaction to an event
                       handles={"payment.done": {"order.completed"}}),
        "inventory": Role(handles={"order.created": {"stock.reserved"}},
                          compensates={"order.created"}),
    },
)
```

- `to_dict()` / `from_dict()` use the canonical encoding that sagaz already has
  (`sagaz.core.storage.canonical`), so the same bytes can be hashed and, later, signed.
- `digest` is a hash of that encoding. Two builds with the same `version` and a different
  `digest` are a defect, and #627 reports it as drift.
- The blueprint must be importable and checkable **without** the role scripts and without
  the bus extras (`kafka`, `redis`, `rabbitmq`), so that CI of the shared package and a
  non-Python consumer can read it. `tests/unit/test_import_hygiene.py` should cover it.
- A role name is the participant name (ADR-029, #571): state and lineage are kept under it.
  `Role.formerly` mirrors `ChoreographedSaga(formerly=...)`: a participant reads its state,
  and recognises itself in a lineage, under any name it had. Renaming a role with `formerly`
  declared is a **minor** change; removing a `formerly` entry is **major**, because
  transactions started under the old name may still be in flight.

**Payload schemas are not part of the blueprint** (decided 2026-12-08). They live in the
schema registry (ADR-014), keyed by event type, with their own compatibility rules. The
blueprint declares event types only, so there is a single source for payload contracts. The
shared package's CI may verify that every event type of the blueprint has a schema (see
"The schema check in CI" in section 7).

The blueprint carries the **protocol** layer of #626 only. Retries, timeouts, the state
backend and listeners stay **local policy** and are not part of it. Public keys are not
part of it either (see "Relation to #672").

### 3. Role scripts are skeletons, not business logic

A `RoleScript` is the part of a participant that has the same shape in every service playing
the role. It is a template method: the script does the common work, the service fills in
the specific part.

```python
# shared package: checkout-choreography
class InventoryScript(RoleScript, role="inventory"):
    @handles("order.created")
    async def reserve(self, event: Event) -> dict: ...     # abstract: returns the stock.reserved payload

    @compensates("order.created")
    async def release(self, event: Event) -> None: ...     # abstract

checkout_choreographer = Choreographer(checkout, scripts=[InventoryScript, ...])

# inventory service
class Inventory(checkout_choreographer.script("inventory")):
    async def reserve(self, event): await stock.reserve(event.data["order_id"]); return event.data
    async def release(self, event): await stock.release(event.data["order_id"])

engine = ChoreographyEngine(bus, choreography=checkout)
engine.register(Inventory())
```

What the script does for every participant of the role:

- binds each `@handles` / `@compensates` method as an ordinary handler and compensation
  (an engine sees a normal participant);
- publishes the declared result event after the method returns (when the handled event
  declares one emitted type), or checks `self.emit()` against the declaration (when it
  declares several);
- refuses at construction a script whose handled or compensated event types differ from
  its role. A script declares no emitted types (they come from the `Role`), so emission is
  checked when `emit()` runs (#757), not at construction.

`@handles` and `@compensates` carry only the event type. Everything else (what is emitted,
the pivot flag) is read from the `Role`, so that the blueprint stays the single source and
the script cannot contradict it silently.

**Emission is declared per handled event** (decided 2026-12-08). `Role.handles` maps each
handled event type to the set of types its handler may emit, and an empty set means the
handler is terminal. `Role.emits` keeps only what a role emits on its own initiative, outside
any handler (an entry point). A role-wide set cannot tell a terminal handler from one that
forgot to publish, which is why the per-handler form replaces the `NO_EMIT` sentinel that an
earlier draft proposed.

#### What a script method receives and returns (decided 2026-12-08)

- **It receives the `Event`**, the type every other sagaz handler already receives
  (`@on_event`; `on()` adds the participant). The correlation id and the tenant are
  `event.saga_id` and `event.tenant_id`; a compensation receives the original event. No new
  context type is introduced, so there is nothing new to version. The cost is that a method
  reads `event.data[...]`; typed payloads are left to the schema registry (section 2).
- **It returns the payload** of the event the handled event declares, when it declares
  exactly one emitted type. A handler that declares several types calls `self.emit()`, which
  is checked against the declaration.
- **Returning `None` from a handler that declares an emitted event is an error**, handled as
  any handler failure (retries, then compensation). Otherwise the transaction would stop
  without a trace: with the first prototype, a method that returned `None` published nothing
  and the tracker, with `stall_after` set, reported the transaction as `stalled`.
- **Publishing nothing on purpose** is written in the blueprint, not in the method: a
  terminal handler declares an empty set and may return `None`. There is no sentinel. A
  handler whose emission depends on the case declares every type it may emit and calls
  `self.emit()` for the one that applies. Detecting a handler of that kind that emits none of
  them is part of #757; the prototype did not exercise it.

Rules, to keep this from becoming orchestration:

- A script holds **no conditional routing** between participants.
- A script holds **no local policy**: no retries, timeouts, state or listeners.
- A script holds **no business logic**. The shared package contains contracts and
  skeletons; each service owns its implementation. (Confirmed by the owner on 2026-12-08.)

#### Validated by a spike (2026-12-08)

A prototype outside the repository (`RoleScript`, `Choreography`, `Role`, `Choreographer`)
was run against the real `ChoreographedSaga` and `ChoreographyEngine` on the in-memory bus,
installed from a copy of `main` (`8266a82`). It uses only the public API. Observed:

| Question | Result |
|---|---|
| A service overrides an abstract script method **without** a decorator: is it the handler? | Yes. Order flow `reserve, charge, ship` ended `completed` |
| Is compensation of a script method run after a downstream failure? | Yes. With `charge` failing, effects were `reserve, release` and the status `rolled_back` |
| A mixed fleet: scripts next to a hand-written `@on_event` participant | Works in the same transaction |
| A script whose handled or compensated types differ from its role | Refused at `Choreographer(...)` with the difference in the message. Emitted types were not part of this check |
| A service that forgets an abstract method | Refused at instantiation (`TypeError`), by `ABCMeta` |
| The naive approach: `@on_event` on an abstract base, undecorated override | **The handler registration is lost** (`handles()` is `False` on the subclass, `True` on the base) |
| A script method returns `None` (the prototype published nothing) | The transaction stopped after `reserve`; the tracker, with `stall_after` set, reported `stalled` |

The mechanism that works: the script's `__init__` registers each binding through the public
imperative `on()` (#560), resolving the method **by name on the instance**, so an override
wins. It needs no marker propagation and no change to `ChoreographedSaga`. The spike
registered handlers with `on()` after `super().__init__()`, which is allowed because the
participant is not declarative and not yet registered.

A second prototype (2026-12-08) changed the methods to receive the `Event`, moved emission
to per-handler declarations, and ran against a **SQLite participant state** (URL
`sqlite://<path>`), with retries and a pivot. Observed:

| Question | Result |
|---|---|
| Happy path on durable state | `completed`; every effect ran once |
| A method fails once and `max_retries` allows it | The retry succeeds; the next event was emitted **once** (no duplicate) |
| A pivot role, then a later failure | `partially_committed`; the ancestors of the pivot are kept; steps before it are not compensated |
| A failure after the process restarts with **new objects** over the same database file | The compensations run from the durable ledger; `rolled_back` |
| A handler that declares an emitted event returns `None` | A `ContractViolation` is recorded and the transaction ends `rolled_back`, instead of stalling |
| A terminal handler returns `None` | Fine; the transaction completes |

One finding is about the engine, not about scripts: `ChoreographyEngine.stop()` closes the
relay but **not** a participant state that the engine built from a URL, so the aiosqlite
connection keeps the process alive after the work is done (25 s and killed in the spike,
0.9 s once the state was closed explicitly). A service that builds the state itself closes
it; a service that passes a URL currently cannot. This is outside this ADR and is #767.

**Not validated, and so not promised by this ADR:**

- PostgreSQL state, the unified saga log (`saga_log=`), several replicas of one role, a
  pivot followed by a restart, deadlines, and the real brokers. Only SQLite and the
  in-memory bus ran.
- `emit()` of an undeclared event type only **logs a warning** today (observed). #757's
  "refuse" is therefore a behaviour change, and it must apply only when `choreography=` is
  set.

### 4. Versioning policy

The blueprint has a semantic version. A change is classified by whether it alters what an
existing participant must do.

| Class | Changes | Rollout |
|---|---|---|
| **Patch** | Documentation, descriptions, metadata | Any order |
| **Minor** | Additive changes an older participant can ignore: a new role, a new handler for an existing event, a new event type nobody depends on for completion, a role rename declared with `formerly` | Deploy **consumers before producers**: nothing emits an event before its handlers exist |
| **Major** | Anything that changes an existing obligation: removing or renaming an event type, changing `completion_events`, changing who handles an event type, adding or removing a compensation or a pivot, a rename without `formerly`, removing a `formerly` entry | All replicas of the affected participants move together |

Notes:

- Adding a compensation is **major**, although it looks additive. Replicas of one
  participant share its name and its state, so a mixed fleet would undo an action in one
  replica and not in another.
- `completion_events=` on `ChoreographyEngine` and `ChoreographyTracker` stays for one
  minor release, deprecated in favour of the blueprint (#626).
- Services pin the shared package to a minor range. The shared package's own CI runs the
  validation of #756 and a **diff against the previous release** that fails if the change
  is classified lower than it is declared. The diff command is new work (see Phases).
- Each engine's manifest (#627) carries the participant name, the blueprint `version` and
  `digest`. #752 already lists "rolling deployments/version overlap" as a case to handle.

#### Mixed versions are expected; the major must match

The blueprint version does **not** have to be identical across participants. Requiring that
would force every service to deploy in lockstep, which a choreography exists to avoid. The
invariant is weaker:

- Live participants may differ in **minor and patch**. This is normal during a rollout.
- All live participants, **and all replicas of one participant**, must share the **major**.
  A major difference means two sides disagree about an obligation (completion events,
  who handles what, who compensates).
- A strict mode that requires an identical `version` and `digest` is opt-in, for teams that
  deploy in lockstep.

#### One engine serves one blueprint version (decided 2026-12-08)

An engine is bound to a single blueprint version. Serving two at once would mean two sets of
handlers for one participant name over the same state, the mixed-replica hazard that makes a
changed compensation a major change. Minor and patch differences already coexist across
processes through the rule above.

A **major** migration runs the new choreography in parallel under a new name (for example
`checkout-v2`, with its own event types), and the old one is drained through its completion
events and deadlines. This is the supported path and should be documented as such.

#### The event stamp (decided 2026-12-08)

Every event published through an engine bound to a blueprint carries an optional field
`choreography` with the value `"<name>@<version>"`, for example `checkout@1.2.0`.

- `begin()`, `emit()` and the control events the engine publishes itself
  (`choreography.compensate`, `choreography.pivoted`, `choreography.compensated`) take it
  from the engine's blueprint.
- It is absent when no blueprint is configured. An event from an older producer lacks it and
  is handled as before.
- The change is wire-compatible: `Event.from_dict` already tolerates fields added later, and
  `to_dict` gains one key. Serializers that declare a schema (the schema registry
  integration, ADR-014) need the field added as **optional with a null default**, which is
  expected to keep BACKWARD compatibility (the registry's default mode). To be confirmed by
  the tests of #758.
- A participant compares the **major** of the stamp with that of its own blueprint, only when
  the names match. A different major is reported (below). A different minor or patch is not:
  it is a normal rollout.
- The stamp is part of the canonical bytes that #724 signs, so it must be defined first.
- Cost: one short string per event, about 15 bytes for `checkout@1.2.0`.

#### How the user is told

Contract problems are reported at the earliest point that can see them, from cheapest to
latest:

| When | Who sees it | What happens |
|---|---|---|
| Building the shared package | Its CI | The release diff fails if the change is classified lower than declared; #756 validation fails |
| Constructing a `Choreographer` or a service class | The service developer | `SagaDefinitionError` for a script whose handled or compensated types differ from its role; `TypeError` for an unimplemented abstract method |
| `register()` (#757) | The service at startup | `SagaDefinitionError` listing each difference from the role |
| Receiving an event stamped with another **major** | The running participant | A warning once per producer and a counter (see below); the event is still handled |
| Reading the map (#627) | The operator | Drift report: mixed majors, same version with different `digest`, undeclared edges |

The run-time row follows an existing precedent: a participant that receives an event with a
cause but no lineage already logs a warning once per producer and counts it in
`sagaz_choreography_events_without_lineage_total`. A version mismatch gets the same
treatment, with its own counter, so that it does not depend on the shared registry being
deployed. It does not refuse the event: dropping events during a rollout would turn a
warning into an outage.

### 5. Relation to #626

This ADR is the design of #626, not a rival to it. It adds `version`, `digest`, the
`Choreographer` container and `RoleScript`, and proposes answers to its open question on
versioning. The AsyncAPI question is deferred: the blueprint's `to_dict()` is the
interchange form for now, and an AsyncAPI export is a later projection of it.

### 6. Relation to #627

The blueprint is the **declared** view. Its serialized form is what the shared package's CI
publishes and what the drift report compares with the **registered** view (manifests) and
the **observed** view (tracker). Acyclicity across services is checked once, on the
blueprint, in the shared package's CI, instead of per process; the run-time check on the
causation chain stays as the last line.

### 7. Relation to #672

- **Keys do not live in the blueprint.** Keys rotate and must overlap during rotation; the
  blueprint's version should not change when a key does. The blueprint names the
  participants; the key registry binds those names to public keys (#725). Whether that
  registry is the shared registry of #751 is answered in the next bullet.
- **Manifests and keys: one storage, two record kinds.** #751 chooses a registry storage
  visible to all services and defines manifests with a heartbeat and an expiry; #725
  defines keys with trust, rotation overlap and revocation. Neither issue mentions the
  other. They should share the **storage mechanism**, decided once in #751, and stay
  **separate record kinds with separate write rights**. A manifest is self-published,
  ephemeral and expires by heartbeat; a key is durable and carries trust. If a manifest
  could write a key, anyone able to publish a manifest could register a key for a
  participant they want to impersonate, and the signatures of #672 would prove nothing.
- **Signatures under a former name** (decided 2026-12-08). A rename declared with
  `Role.formerly` (section 2) must not break verification while old and new participants
  run together, so the key registry of #725 reads the blueprint's `formerly` as aliases:
  - during the overlap, a key registered for `P` verifies events whose `source` is `P` or any
    of its `formerly` names, and events emitted under the former name by a participant that
    has not been redeployed;
  - the alias grants no rights beyond the role's: it never lets a name verify as a role other
    than the one that lists it;
  - a former name that equals the current name of another role is refused when the
    blueprint is built, so a rename cannot be used to claim another participant's identity;
  - removing the `formerly` entry ends the alias, and the blueprint treats that as major
    (section 4), which is the moment the overlap is over;
  - the aliases come from the signed blueprint, never from the key record, so publishing a
    key cannot create one.
  The rule is stated for #725; the exact key-record fields are decided there.
- **Source authorization.** The blueprint says which role may emit which *business* event
  type. #727 can therefore check, besides the signature, that `source` is allowed to emit
  that type. This answers "which event types and in whose name" for business events. It
  does not help for control events (`choreography.compensate` and others), which any
  participant may publish; those rely on the signature alone.
- **The envelope field.** Events carry the choreography name and version (the event stamp,
  section 4). The field must be part of the canonical bytes that #724 defines, or it can be
  altered unnoticed. It must therefore be defined **before** #724 freezes the canonical form. `Event.from_dict`
  already tolerates fields added later, so the change is wire-compatible in memory. On the
  Avro envelope it is added to `_FIELDS["choreography"]` as nullable with a null default,
  the precedent of `trace_context` and `lineage`. Tested with fastavro (2026-12-08): data
  written without the field is read by the new schema with `None` (BACKWARD), data written
  with it is read by the old schema, which ignores it (FORWARD), and the JSON Schema
  envelope does not restrict extra keys. **One trap:** an envelope schema that does not yet
  carry the field **silently drops** the stamp at serialization, with no error. Producers
  that stamp events must therefore not be deployed before the serializer's envelope
  includes the field; #758 should test it.
- **The schema check in CI** (decided 2026-12-08). The shared package may check offline that
  every business event type of the blueprint is a key of the serializer's `payload_schemas`,
  failing the build otherwise. It needs no registry connection, only the blueprint and the
  mapping. It stays a **later phase**, after #755 and #757, and applies only to services
  that publish through the Kafka bus with a registry, which is the only wiring of the
  registry in choreography today. **A prior gap it exposes:** the Kafka bus passes every
  event, control events included, through the serializer, and `choreography.compensate`,
  `.compensated` and `.pivoted` have no schema, so with the default `on_missing="error"` a
  registry-backed Kafka deployment fails to serialize them (checked on the serializer with
  confluent installed; the bus was read, not run against a broker). The check must exclude
  control events only after they are given schemas or `on_missing="json"` is documented for
  them; this is #768.
- The shared package is code that every service executes. Pinning and verifying the
  package is a supply-chain concern outside sagaz; the signed events of #672 protect the
  bus, not the package.

## Consequences

**Positive**

- One place defines the protocol, checks it in CI (reachability, completion, acyclicity),
  and gives #627 and #672 the object they need.
- A service cannot misname an event or forget a compensation: the type checker, the
  construction-time check and `register()` catch it.
- Per-role boilerplate is written once.

**Negative and risks**

- A shared package couples deployments. The mitigation is the scope of section 3 (contracts
  and skeletons only) and the version policy of section 4.
- Role scripts are Python only. Other languages use the serialized blueprint.
- The state interface may need new atomic operations if scripts later take on more
  per-participant work. The same pressure exists in #629 (join) and #676 (handler in
  flight), so those should share one design.
- Overriding a script method must not lose the handler registration. The spike shows that
  the naive decorator approach does, and that binding by name through `on()` does not (see
  "Validated by a spike"). It was tested on the in-memory bus only.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Blueprint only, no scripts (#626 as written) | Valid and the first phase. It leaves the per-role wiring to every service |
| Scripts with the business logic | Maximum reuse, but it couples teams and releases, which a choreography exists to avoid |
| A registry service as the source of truth | A runtime dependency and a coordinator in disguise (ADR-029). The registry of #627 stays an observation tool, not an authority |
| AsyncAPI as the source of truth | Loses sagaz semantics (compensation, pivots) and Python types. It stays an export |

## Phases

1. **#755**: `Choreography`, `Role` (with `formerly`), `version`, `digest`, serialization, and
   the `Choreographer` and `RoleScript` contracts (no execution).
2. **#756**: validation, run in the shared package's CI.
3. **#757**: `register()` / `emit()` enforcement, and scripts registering as ordinary
   participants through `on()`. Refusing an undeclared `emit()` changes today's warning, so
   it applies only when `choreography=` is set. A method receives the `Event`; returning
   `None` where the handled event declares an emission is an error, and a terminal handler
   declares an empty set. The binding is tested with a durable state, retries and a pivot
   (the second spike ran these on SQLite; the issue repeats them as tests, and adds
   PostgreSQL). Split it into a child of its own only if it grows beyond M.
4. **#758**: the rules of section 4, the event stamp and the mismatch warning, the
   `completion_events=` deprecation and the release diff. It also covers removing a `formerly`
   entry as a major change, the migration of a major through a new choreography name, and
   the optional, null-default stamp in schemas, with a test that an envelope without the field
   does not silently drop it for a stamping producer. The stamp must land before #724 freezes
   the canonical form.
5. Dependants: #752 (manifests carry name, version, digest), #753 (drift rules), #724
   (canonical bytes include the envelope field), #727 (source authorization).
   #725 also takes the alias rule for former names (section 7).
6. Later: the offline schema check in the shared package's CI (section 7), after phases 1
   to 3.

## Open questions

**Decided on 2026-12-08**

1. The event stamp, `choreography: "<name>@<version>"` (section 4). The field name is settled
   in #758.
2. Binding by name through `on()` (see the spike).
3. Manifests and keys: one storage mechanism, two record kinds with separate write rights
   (section 7).
4. A script method receives the `Event` (section 3).
5. Payload schemas stay in the schema registry, not in the blueprint (section 2).
6. One engine serves one blueprint version; a major migration runs a new choreography name
   in parallel (section 4).
7. `Role.formerly` mirrors the participant's; adding it is minor, removing it is major
   (sections 2 and 4).
8. A script method that returns `None` where the handled event declares an emitted event is
   an error; publishing nothing is written in the blueprint (section 3).
9. Binding with a durable state, retries and a pivot: validated on SQLite with a second
   prototype (section 3). PostgreSQL, the unified log and replicas stay untested.
10. Signatures under a former name: the key registry reads `Role.formerly` as aliases for
    the overlap (section 7).
11. No `NO_EMIT` sentinel: emission is declared per handled event, and an empty set marks a
    terminal handler (section 3). This replaces the sentinel an earlier draft proposed.
12. The schema check in CI is an offline comparison of the blueprint's business event types
    with the serializer's schemas, in a later phase (section 7).

**Still open**

1. **Control-event schemas.** `choreography.compensate`, `.compensated` and `.pivoted` have no
   schema, so a Kafka deployment with a registry and `on_missing="error"` cannot publish them.
   Whether to ship their schemas with sagaz or to document `on_missing="json"` is decided
   outside this ADR (#768).
2. **Participant state lifecycle.** `ChoreographyEngine.stop()` does not close a state the
   engine built from a URL. The fix is outside this ADR (#767).
3. **Untested configurations.** PostgreSQL state, the unified saga log, several replicas of a
   role and a pivot followed by a restart have not been run with script-bound handlers.

## References

- #626, #755, #756, #757, #758: shared protocol.
- #627, #751 to #754: map across services.
- #672, #724 to #727: signed events.
- #571: participant identity and `formerly`.
- ADR-029: choreography. ADR-041: unified saga log.
