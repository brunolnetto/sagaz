# Share the protocol

This guide shows how to declare, once, what the participants of a choreography agree
on, and how to check it. Each service configures its own engine. Without a shared
declaration, the agreement between them is implicit, and a mismatch breaks transactions
silently.

## Declare the choreography

The participants must agree on four things:

- which event types exist;
- who handles and who emits each one;
- who compensates;
- which events end a transaction.

Declare them in a `Choreography`, in a package that every participating service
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

A role's name is the participant's `name=`. `Role.handles` maps each handled event type
to what its handler may emit. An empty set marks a terminal handler. `Role.emits` lists
the entry points, the types a participant publishes with `begin()`.

The definition is frozen and checked when it is built. A mistake raises
`SagaDefinitionError` naming the field. `to_dict()` and `from_dict()` serialize it, and
its `digest` is the same in every process.
[The protocol of a choreography](../../reference/choreography-protocol.md) describes
every field and check.

## Enforce it in each engine

Give the choreography to every engine and to the tracker:

```python
engine = ChoreographyEngine(bus, choreography=checkout)
```

The engine then enforces each participant's role:

- `register()` refuses a participant whose handlers, compensations, pivots or joins
  differ from its role.
- `emit()` refuses an event type that the role does not declare there.

[Enforcing the roles](../../reference/choreography-protocol.md#enforcing-the-roles)
lists each check and the errors.

## Ship role scripts

The shared package can also ship **role scripts**. A role script is a skeleton of the
methods that every service playing a role implements:

- each method is marked `@handles(event_type)` or `@compensates(event_type)`;
- each method has the signature `(self, event: Event)`.

A `Choreographer(checkout, scripts=[...])` holds the scripts. It refuses a script whose
handled or compensated types differ from its role. It also refuses two scripts for one
role, and a script for an undeclared role.

A script carries no routing between participants, no local policy and no business
logic. Local policy means retries, timeouts, state and listeners. Each service owns its
implementation. [`Choreographer` and `RoleScript`](../../reference/choreography-protocol.md#choreographer-and-rolescript)
shows a script and how a service implements it.

## Check the graph in CI

Run the graph checks in the shared package's CI:

```python
findings = checkout.check_graph()   # a tuple, empty when the graph is sound
checkout.validate()                 # raises ChoreographyGraphError if it is not
```

They check that every handled event is produced and that every transaction can
complete. [Checking the graph](../../reference/choreography-protocol.md#checking-the-graph)
lists the rules.

## Release a new version

Participants deploy independently, so two versions of the protocol run side by side
for a while. Compare each release with the previous one in CI:

```python
previous = Choreography.from_dict(json.loads(Path("checkout-1.2.0.json").read_text()))
checkout.check_release(previous)  # raises ChoreographyReleaseError if unsound
```

`check_release()` refuses a version bump smaller than the change. `release_diff()`
returns the same comparison as data. The engine stamps the
events it publishes with the choreography's name and version.
[Versioning](../../reference/choreography-protocol.md#versioning) lists the classes of
change, the order to roll them out, and what the stamp checks.
