# The protocol of a choreography

In a choreography each service runs its own `ChoreographyEngine`, so the contract between
participants is implicit: when a setting that other participants depend on differs, the
transaction breaks and nothing reports it ([#626]). Sagaz lets you declare that contract
once, as data, in a package every participating service imports. This page is the contract
of those types ([#755], design in [ADR-044](../architecture/adr/adr-044-choreography-blueprint-and-role-scripts.md)).

What exists today is the **declaration**: the types, their checks, their serialized form
and their identity; the [check of its graph](#checking-the-graph) ([#756]); and its
[enforcement](#enforcing-the-roles) by an engine built with `choreography=` ([#757]).
Versioning is a later issue, listed [below](#what-builds-on-it).

## Protocol and local policy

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
are not declared. Nothing of local policy, and no key ([#672]), is part of it.

## The types

All of them are in `sagaz.choreography`. `Choreography` and `Role` are in
`sagaz.choreography.protocol`, which imports no bus extra (`kafka`, `redis`, `rabbitmq`),
so a shared package's CI, or a tool, can read a blueprint without them.

```python
from sagaz.choreography import Choreography, Role

checkout = Choreography(
    "checkout",
    version="1.2.0",
    completion_events={"order.completed"},
    roles={
        "orders": Role(
            emits={"order.created"},  # an entry point: begin(), not a reaction
            handles={"payment.done": {"order.completed"}},
        ),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}},
            compensates={"order.created"},
        ),
        "payments": Role(
            handles={"stock.reserved": {"payment.done"}},
            pivots={"stock.reserved"},
            formerly=["billing"],
        ),
    },
)
```

### `Role`

What one participant does. The role's name is the key it has in `Choreography.roles`, and
it is the participant's `name=`: state and lineage are kept under it.

| Field | Type | Meaning | Participant counterpart |
|---|---|---|---|
| `handles` | `Mapping[str, frozenset[str]]` | Each event type handled, mapped to the event types its handler may emit. An empty set is a **terminal** handler: it publishes nothing, on purpose | `@on_event(event_type, emits=...)` |
| `emits` | `frozenset[str]` | Event types emitted on the role's own initiative, outside any handler: the entry points | `begin()` |
| `compensates` | `frozenset[str]` | Handled event types whose action has a compensation | `@compensate(event_type)` |
| `pivots` | `frozenset[str]` | Handled event types whose handler is a point of no return | `@on_event(pivot=True)` |
| `formerly` | `frozenset[str]` | Names the participant had before a rename | `ChoreographedSaga(formerly=)` |
| `description` | `str` | Free text for people | |

`role.emitted` is every type the role may emit (entry points and handler results), and
`role.event_types` adds the handled ones.

### `Choreography`

| Field | Type | Meaning |
|---|---|---|
| `name` | `str` | The choreography's name |
| `version` | `str` | A semantic version, `MAJOR.MINOR.PATCH` (pre-release and build suffixes allowed). Default `"1.0.0"` |
| `completion_events` | `frozenset[str]` | The event types that end a transaction successfully |
| `roles` | `Mapping[str, Role]` | Each participant's name, mapped to its role, sorted by name |
| `description` | `str` | Free text for people |

Reading it:

- `major`: the major of `version`, as an `int`;
- `event_types`: every event type declared;
- `handlers_of(event_type)` and `emitters_of(event_type)`: the roles that handle it, and
  those that may emit it;
- `role_name(participant)`: the role a participant plays, by its current name or a former
  one; `None` for a stranger.

### `Choreographer` and `RoleScript`

A `Choreographer` is what a shared package exports: one `Choreography` and the
`RoleScript` of some of its roles. It runs nowhere; it is a library object, not a service.

A `RoleScript` is the part of a participant that every service playing the role has in
common: a skeleton of abstract methods marked `@handles(event_type)` and
`@compensates(event_type)`, bound to its role with `role=`.

```python
from sagaz.choreography import Choreographer, Event, RoleScript, compensates, handles

class InventoryScript(RoleScript, role="inventory"):
    @handles("order.created")
    async def reserve(self, event: Event) -> dict: ...  # returns the stock.reserved payload

    @compensates("order.created")
    async def release(self, event: Event) -> None: ...

checkout_choreographer = Choreographer(checkout, scripts=[InventoryScript])

# In the inventory service: override the methods, without the decorators.
class Inventory(checkout_choreographer.script("inventory")):
    async def reserve(self, event):
        await stock.reserve(event.data["order_id"])
        return event.data

    async def release(self, event):
        await stock.release(event.data["order_id"])
```

The contract of a script:

- A method has the signature `(self, event: Event)`, as every sagaz handler. A
  compensation receives the original event.
- A handler returns the payload of the event its handled event declares in
  `Role.handles`. A terminal handler (an empty set) may return `None`. There is no
  "emit nothing" sentinel: publishing nothing on purpose is written in the blueprint.
- `@handles` and `@compensates` carry the event type only. What a handler emits, and
  whether it is a pivot, come from the `Role`, so the script cannot contradict it.
- A script carries **no routing** between participants, **no local policy** (retries,
  timeouts, state, listeners) and **no business logic**. Each service owns its
  implementation.
- The marked methods are abstract: the script itself cannot be instantiated, and a
  service that forgets one gets a `TypeError` when it instantiates its class.

A script **is** a participant ([#757]): `RoleScript` is a `ChoreographedSaga`, so the
service registers an instance of its class with an engine, as any participant. See
[running a script](#running-a-script).

## What is checked on construction

Every check raises `SagaDefinitionError` with a message naming the field, as the rest of
sagaz does ([#731]).

| Where | Refused |
|---|---|
| Event types (in `handles`, its values, `emits`, `compensates`, `pivots`, `completion_events`, `@handles`, `@compensates`) | An empty string, a single string where a list is expected, a type listed twice, the wildcard `"*"`, a control event (`choreography.compensate`, `.compensated`, `.pivoted`, `.participant`) |
| `Role` | No handled and no emitted type; a `compensates` or `pivots` entry the role does not handle; a former name that is empty, reserved (`__sagaz_`) or listed twice |
| `Choreography` | An empty or reserved name; a `version` that is not semantic; no role; a role that is not a `Role`; no completion event; a completion event that no role handles or emits; a former name that is another role's name, or a former name of two roles |
| `RoleScript` subclass | An empty `role=`; a subclass binding another role than its base; two methods marked for one event type; a marked function that does not take `(self, event)` |
| `Choreographer` | A script that is not a `RoleScript` subclass or binds no role; a script for a role the choreography does not declare (or names by a former name); two scripts for one role; a script whose `@handles` or `@compensates` types differ from its role's, each difference listed |

These are the checks of **one definition's shape**. Whether the graph is sound is checked
on demand, [below](#checking-the-graph).

## Checking the graph

Whether the event graph is sound is checked on demand, not on construction ([#756]):

```python
findings = checkout.check_graph(external_events={"payment.confirmed"})  # a tuple
checkout.validate(external_events={"payment.confirmed"})  # raises if it is not empty
```

- `check_graph()` returns every finding at once, a tuple of `GraphFinding`, empty when the
  graph is sound. A `GraphFinding` has `rule`, `events` and `roles` (both sorted tuples:
  what is involved) and `message`; `str(finding)` is `"[rule] message"`.
- `validate()` raises `ChoreographyGraphError`, a `SagaDefinitionError`, whose message
  lists every finding and whose `findings` attribute holds them.
- Run it where the definition is published: a test in the shared package's CI
  (ADR-044). It is not run on construction, since a definition must still be buildable,
  loadable with `from_dict()` and comparable while incomplete: during a rollout, in a
  tool, or before the external producers are known.
- `external_events` names event types produced outside the choreography: a service that
  does not use sagaz, a webhook. They are produced and entry points of the graph. They are
  an argument, not a field: they are not part of `to_dict()` or the `digest`. To keep one in
  the definition instead, declare a role for it that only `emits` the type. Each is
  checked as any event type (`SagaDefinitionError` naming `external_events`).

### The graph

One node per event type, and an edge `e → t` for each role whose handler of `e` may emit
`t` (`Role.handles`). The **entry points** are the types a role emits on its own
initiative (`Role.emits`, where `begin()` starts a transaction) and the external events.
A handler that declares several types emits one of them, and every handler of an event
runs (fan-out); a path follows any declared edge, so "reachable" means "on some path".

### The rules

Findings come in this order (`GRAPH_RULES`), sorted by event within a rule:

| Rule | Reported when | `events` / `roles` |
|---|---|---|
| `no_entry_point` | No role has `emits` and no event is external: no transaction can start | none |
| `unproduced` | A handled event that no role emits and that is not external | the event / its handlers |
| `unreachable` | A handled event that some role emits, but that no path from an entry point reaches | the event / its handlers and emitters |
| `unhandled` | An event a role emits, or an external one, that no role handles and that is not a completion event: a transaction that publishes it goes no further | the event / its emitters |
| `completion_unreachable` | A completion event on no path from an entry point | the event / its emitters |
| `cannot_complete` | A role's entry point (`Role.emits`) from which no completion event is reachable: such a transaction neither completes nor compensates unless a deadline expires | the entry point / the roles that begin with it |
| `cycle` | Events that lead back to themselves (one finding per cycle; a handler that emits what it handles is one) | the events of the cycle / the roles whose handlers close it |
| `emits_after_completion` | A handler of a completion event that may emit: participants do not act on a transaction's events after its completion ([#816]) | the completion event and what it emits / the role |
| `compensated_pivot` | A role that pivots on an event and compensates it: a pivot's own action is never compensated, so the compensation never runs | the event / the role |

Without an entry point nothing is reachable, so `unreachable` and `completion_unreachable`
are left out and only `no_entry_point` says so.

What it does not report:

- **A terminal handler** (an empty set) on an event that is not a completion event.
  Publishing nothing is declared, on purpose, and a side branch (a notification, an audit
  log) that ends while another branch completes is sound.
- **A choice that leads nowhere.** When a handler may emit `a` or `b` and only `a`
  leads to completion, the transaction can still complete; whether the case that emits
  `b` ends the transaction through a failure is the handler's business.
- **`cannot_complete` with an external producer that leads to completion.** What makes
  an external producer send its event is not declared, so it may continue any
  transaction (a payment provider's webhook, for example). If an external event reaches a
  completion event, no entry point is reported.

A sound blueprint and a run that completes are different things: the graph says that a
path exists, not that a run takes it. The [tracker](../patterns/choreography.md) still
reports a transaction that stops as `stalled`.

## Enforcing the roles

An engine enforces the blueprint when it is given one ([#757]):

```python
from sagaz.choreography import ChoreographyEngine, EventBus

engine = ChoreographyEngine(EventBus(), choreography=checkout)
engine.register(Inventory())  # a RoleScript subclass, or a hand-written ChoreographedSaga
```

Without `choreography=`, nothing below applies and an engine behaves as before.

### At `register()`

The participant's role is found by its `name`, or by a former name (`Role.formerly`):
a participant still named `billing` plays `payments`. Its declaration is then compared
with the role, and `register()` raises `SagaDefinitionError` listing **every**
difference, before anything is subscribed (a participant it would replace stays):

| Compared | The participant's side | Refused when |
|---|---|---|
| Handlers | `@on_event` / `on()` event types | One the role does not handle (a wildcard `"*"` included), or one it handles and the participant does not |
| Compensations | `@compensate` / `on(compensation=)` | Missing or extra, against `Role.compensates` |
| Pivots | `pivot=True` | Missing or extra, against `Role.pivots` |
| Emitted types | `emits=` of a handler | Different from the role's set for that event. Leaving `emits=` out is fine: the role's applies |

```text
participant 'payments' does not match role 'payments': handler missing for
['stock.reserved']; compensation for ['order.created'], which the role does not
declare; pivot missing for ['stock.reserved']
```

A name that is no role's (current or former) is refused too. A hand-written participant
and a script are checked by the same code; the engine has none specific to scripts.

`completion_events=` defaults to the blueprint's; giving a different set is refused
(which events end a transaction is protocol).

### When it emits

A participant bound to a role emits only what the role declares:

- in a handler, the types `Role.handles` maps the handled event to;
- outside a handler (`begin()`, or `emit()` with no event in hand), its entry points,
  `Role.emits`.

Anything else raises `ContractViolationError` (a `SagaError`; `participant`,
`event_type` and `violation` attributes) and nothing is published. In a handler it is a
handler failure: retried, then compensated. Without `choreography=`, an `emit()` of a type
a handler did not declare in `emits=` only logs a warning, as before.

A handler whose event declares emitted types must emit **one of them**. One that returns
without emitting fails with `ContractViolationError`, as any handler failure: retried,
then the transaction is compensated and ends `rolled_back`, not `stalled`. A terminal
handler (an empty set) may emit nothing. Without `choreography=`, a hand-written handler
that emits nothing is not checked.

Every violation is logged and counted in `sagaz_choreography_contract_violations_total`,
labelled `participant`, `event_type` (emitted, or handled) and `violation`:

| `violation` | When |
|---|---|
| `undeclared_emit` | An `emit()` or `begin()` of a type the role does not declare there |
| `missing_emit` | A handler that must emit one of its types emitted none |
| `bad_payload` | A script handler returned a payload it cannot emit (below) |

### Running a script

An instance of a script's subclass is a participant named after its role (`name=` to
choose another, a former one for example). Its constructor binds each `@handles` method
with the public `on()`, resolving it **by name** on the instance, so the service's
override is the handler; each `@compensates` method becomes its compensation. What the
handler emits and whether it is a pivot come from the role:

- **One** emitted type: the method returns that event's payload (a mapping), which is
  emitted. Returning `None` emits nothing, so it fails (`missing_emit`).
- **Several**: the method calls `self.emit()` with the one that applies. Returning a
  payload is refused (`bad_payload`), since it would not say which type it is.
- **None** (terminal): the method returns `None`.

A script knows its role's emissions from its blueprint, so it must be held by a
`Choreographer` before it is instantiated (`SagaDefinitionError` otherwise), and one
script class is held by one blueprint. These checks of what it emits apply with or
without `choreography=` on the engine; the [registration checks](#at-register) need it.

### Protocol and local policy, enforced

The [table above](#protocol-and-local-policy) decides what is enforced:

| Layer | Set by | Enforced |
|---|---|---|
| Protocol: event types, who handles, emits, compensates and pivots | The blueprint | At `register()` and on every emission, with `choreography=` |
| Protocol: completion events | The blueprint | The engine's default; a different `completion_events=` is refused |
| Local policy: retries, timeouts | The engine (`default_max_retries`, `default_timeout`), or a hand-written handler | Never; a script cannot set them |
| Local policy: state, listeners | The engine (`state=`, `saga_log=`, `listeners=`) | Never |

A script holds no local policy, and it is **refused** rather than ignored, where it is
written: a script method marked `@on_event` or `@compensate` (they carry retries and
timeouts), in the shared script or a service's subclass, and a script that binds a role
(`role=`) and sets `deadline_policy`, `max_tracked_transactions` or `retry_policy`. A
service's subclass may set those three: they are its own policy. A script's handlers use
the engine's retry defaults.

### Not covered yet

The script binding is tested on the in-memory bus with a participant state in memory,
in SQLite and in PostgreSQL: a retry emits the next event once, a failure after a pivot
ends `partially_committed` and keeps what led to it, and new objects over the same
database compensate from the ledger. The unified saga log (`saga_log=`), several
replicas of one role, and a pivot followed by a restart are not.

## Identity and serialization

- **Immutable.** Assigning a field raises `FrozenInstanceError`; the sets are `frozenset`
  and the mappings read-only. The constructors copy what they are given.
- **Equal and hashable.** Two definitions are equal when every field is; equal
  definitions hash alike and can be set members or dict keys.
- **`to_dict()` / `from_dict()`.** `to_dict()` returns plain data, sets as sorted lists,
  roles sorted by name, passed through `sagaz.core.storage.canonical`:

  ```json
  {
    "schema": 1,
    "kind": "sagaz.choreography",
    "name": "checkout",
    "version": "1.2.0",
    "description": "",
    "completion_events": ["order.completed"],
    "roles": {
      "inventory": {
        "handles": {"order.created": ["stock.reserved"]},
        "emits": [],
        "compensates": ["order.created"],
        "pivots": [],
        "formerly": [],
        "description": ""
      }
    }
  }
  ```

  `from_dict()` runs the constructor's checks, and refuses another `kind`, a `schema` it
  does not read and an unknown key. `from_dict(to_dict(c)) == c`.
- **`canonical_bytes()` and `digest`.** The bytes are the JSON of `to_dict()` with sorted
  keys, no whitespace (`","` and `":"` separators), non-ASCII characters escaped, in
  UTF-8. `digest` is `"sha256:"` and the hex SHA-256 of those bytes. It depends only on
  the content, not on input order, the process or the Python version, and any field that
  differs, a `description` included, changes it. Two builds with the same `version` and
  different digests are a defect, which the map of [#627] reports as drift.

`schema` is the version of this layout, not of the choreography: a change to the layout
raises it, and an older sagaz then refuses the data rather than misreading it.

## What builds on it

| Issue | Builds on |
|---|---|
| [#756] validation | Done: `check_graph()` and `validate()`, [above](#checking-the-graph) |
| [#757] enforcement | Done: [`choreography=`](#enforcing-the-roles) on the engine, checked at `register()` and on every emission; `RoleScript` runs as a participant |
| [#758] versioning | `version` and `major`; the event stamp `"<name>@<version>"` (an engine's blueprint is `engine.choreography`); the change classes (adding a `formerly` entry is minor, removing one is major); deprecating `completion_events=` on the engine (which already defaults to the blueprint's) and the tracker in favour of the definition |
| [#627] map | Manifests carry the participant, `version` and `digest`; `to_dict()` is the declared view |
| [#629] join | Joins and convergent entry points are declared in the blueprint; `Role.emits` already marks entry points |
| [#672] signed events | `canonical_bytes()` follows the same canonical encoding; `Role.formerly` gives the key registry its aliases; `Role.emitted` says which business event types a source may publish |

An engine without `choreography=` is configured as before, and `completion_events=` stays
per engine and per tracker until [#758].

[#626]: https://github.com/brunolnetto/sagaz/issues/626
[#627]: https://github.com/brunolnetto/sagaz/issues/627
[#629]: https://github.com/brunolnetto/sagaz/issues/629
[#672]: https://github.com/brunolnetto/sagaz/issues/672
[#731]: https://github.com/brunolnetto/sagaz/issues/731
[#755]: https://github.com/brunolnetto/sagaz/issues/755
[#756]: https://github.com/brunolnetto/sagaz/issues/756
[#757]: https://github.com/brunolnetto/sagaz/issues/757
[#758]: https://github.com/brunolnetto/sagaz/issues/758
[#816]: https://github.com/brunolnetto/sagaz/issues/816
