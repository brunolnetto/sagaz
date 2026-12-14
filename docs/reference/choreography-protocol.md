# The protocol of a choreography

In a choreography each service runs its own `ChoreographyEngine`, so the contract between
participants is implicit: when a setting that other participants depend on differs, the
transaction breaks and nothing reports it ([#626]). Sagaz lets you declare that contract
once, as data, in a package every participating service imports. This page is the contract
of those types ([#755], design in [ADR-044](../architecture/adr/adr-044-choreography-blueprint-and-role-scripts.md)).

What exists today is the **declaration**: the types, their checks, their serialized form
and their identity. Engines do not read it yet. Checking the graph, enforcing roles on a
running participant and versioning are later issues, listed [below](#what-builds-on-it).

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

Running a script as a participant is not there yet ([#757]): today a script is a contract
that `Choreographer` checks.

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

These are the checks of **one definition's shape**. Whether the graph is sound (every
handled event is produced by a role or an external producer, every transaction can reach a
completion event, no cycle) is [#756], run on demand, typically in the shared package's CI.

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
| [#756] validation | `event_types`, `handlers_of`, `emitters_of`, `Role.handles` (per-handler emissions), `completion_events`: reachability, completion paths, compensations and acyclicity, on a constructed `Choreography` |
| [#757] enforcement | `ChoreographyEngine(bus, choreography=...)`: `register()` resolves the participant with `role_name()` and compares its handlers, compensations and pivots with the `Role`; `emit()` checks `Role.emitted`; a `RoleScript` binds its methods through `on()` using `handled` and `compensated` |
| [#758] versioning | `version` and `major`; the event stamp `"<name>@<version>"`; the change classes (adding a `formerly` entry is minor, removing one is major); deprecating `completion_events=` on the engine and the tracker in favour of the definition |
| [#627] map | Manifests carry the participant, `version` and `digest`; `to_dict()` is the declared view |
| [#629] join | Joins and convergent entry points are declared in the blueprint; `Role.emits` already marks entry points |
| [#672] signed events | `canonical_bytes()` follows the same canonical encoding; `Role.formerly` gives the key registry its aliases; `Role.emitted` says which business event types a source may publish |

Until [#757], an engine is configured as before, and `completion_events=` stays per engine
and per tracker.

[#626]: https://github.com/brunolnetto/sagaz/issues/626
[#627]: https://github.com/brunolnetto/sagaz/issues/627
[#629]: https://github.com/brunolnetto/sagaz/issues/629
[#672]: https://github.com/brunolnetto/sagaz/issues/672
[#731]: https://github.com/brunolnetto/sagaz/issues/731
[#755]: https://github.com/brunolnetto/sagaz/issues/755
[#756]: https://github.com/brunolnetto/sagaz/issues/756
[#757]: https://github.com/brunolnetto/sagaz/issues/757
[#758]: https://github.com/brunolnetto/sagaz/issues/758
