"""Graph checks of a choreography's protocol (#756, ADR-044).

Construction checks one definition's shape (``_protocol_checks``). These checks read the
whole graph: which event leads to which, through which role, from the entry points to the
completion events. They run on demand, ``Choreography.check_graph()`` or ``.validate()``,
typically in the CI of the package that shares the definition, and return every finding
at once, each naming the events and roles involved.

The graph has one node per event type and one edge ``e -> t`` for each role whose handler
of ``e`` may emit ``t`` (``Role.handles``). Entry points are the types a role emits on its
own initiative (``Role.emits``, where a transaction begins) and the types declared as
produced outside the choreography (``external_events``). A handler that may emit several types emits one of
them; reachability follows every declared edge, so "reachable" means "on some path". A
join's edges are taken only once every one of its event types is reached (#1034).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

import sagaz.choreography._protocol_checks as checks
from sagaz.core.exceptions import SagaDefinitionError

__all__ = ["RULES", "ChoreographyGraphError", "GraphFinding", "check_graph", "convergent_entries"]

#: Every rule, in the order findings are reported.
RULES = (
    "no_entry_point",
    "unproduced",
    "unreachable",
    "join_unreachable",
    "unhandled",
    "completion_unreachable",
    "cannot_complete",
    "cycle",
    "emits_after_completion",
    "compensated_pivot",
)


class _Role(Protocol):
    @property
    def handles(self) -> Mapping[str, frozenset[str]]: ...
    @property
    def emits(self) -> frozenset[str]: ...
    @property
    def compensates(self) -> frozenset[str]: ...
    @property
    def pivots(self) -> frozenset[str]: ...
    @property
    def joins(self) -> frozenset[frozenset[str]]: ...


class Choreography(Protocol):
    """What the checks read of a ``protocol.Choreography`` (no import: no cycle)."""

    @property
    def roles(self) -> Mapping[str, _Role]: ...
    @property
    def completion_events(self) -> frozenset[str]: ...
    @property
    def event_types(self) -> frozenset[str]: ...
    def handlers_of(self, event_type: str) -> frozenset[str]: ...
    def emitters_of(self, event_type: str) -> frozenset[str]: ...


@dataclass(frozen=True)
class GraphFinding:
    """One defect of a choreography's graph.

    ``rule`` is one of :data:`RULES`; ``events`` and ``roles`` are the event types and
    the role names involved, sorted; ``message`` says what is wrong, naming them.
    """

    rule: str
    events: tuple[str, ...]
    roles: tuple[str, ...]
    message: str

    def __str__(self) -> str:
        return f"[{self.rule}] {self.message}"


class ChoreographyGraphError(SagaDefinitionError):
    """``Choreography.validate()`` found defects; :attr:`findings` lists every one."""

    def __init__(self, name: str, findings: tuple[GraphFinding, ...]) -> None:
        self.findings = findings
        lines = "\n".join(f"- {finding}" for finding in findings)
        super().__init__(f"choreography {name!r} has {len(findings)} graph defect(s):\n{lines}")


def check_graph(
    choreography: Choreography, external_events: Iterable[str] = ()
) -> tuple[GraphFinding, ...]:
    """Every finding of the graph checks on *choreography*, in :data:`RULES` order."""
    graph = _Graph(choreography, checks.event_types("external_events", external_events))
    findings = [
        *graph.no_entry_point(),
        *graph.unproduced(),
        *graph.unreachable(),
        *graph.join_unreachable(),
        *graph.unhandled(),
        *graph.completion_unreachable(),
        *graph.cannot_complete(),
        *graph.cycles(),
        *graph.emits_after_completion(),
        *graph.compensated_pivots(),
    ]
    return tuple(findings)


def convergent_entries(choreography: Choreography) -> frozenset[str]:
    """The entry points that start part of a join only (#1034).

    A transaction started by one of them completes a join only if another entry point
    starts it too: they converge, so each keeps its own ``begin()`` claim.
    """
    graph = _Graph(choreography, frozenset())
    return frozenset(e for e in graph.begins if graph.converging([e]) != [e])


def _finding(rule: str, events: Iterable[str], roles: Iterable[str], message: str) -> GraphFinding:
    return GraphFinding(rule, tuple(sorted(events)), tuple(sorted(roles)), message)


def _names(values: Iterable[str]) -> str:
    return ", ".join(repr(value) for value in sorted(values))


class _Graph:
    def __init__(self, choreography: Choreography, external: frozenset[str]) -> None:
        self.roles = choreography.roles
        self.completion = choreography.completion_events
        self.external = external
        self.handlers = {e: choreography.handlers_of(e) for e in choreography.event_types}
        self.emitters = {e: choreography.emitters_of(e) for e in choreography.event_types}
        self.edges: dict[str, set[str]] = {}  # every edge: what cycles read
        self.free: dict[str, set[str]] = {}  # the edges of handlers that are no join's
        #: Each join's event types and what its handler may emit.
        self.joined: list[tuple[frozenset[str], frozenset[str]]] = []
        for role in self.roles.values():
            fed = frozenset().union(*role.joins)
            for handled, emitted in role.handles.items():
                self.edges.setdefault(handled, set()).update(emitted)
                if handled not in fed:
                    self.free.setdefault(handled, set()).update(emitted)
            for types in sorted(role.joins, key=sorted):
                self.joined.append((types, role.handles[min(types)]))
        self.joins = [types for types, _ in self.joined]
        self.begins = frozenset().union(*(r.emits for r in self.roles.values()))
        self.entries = self.begins | external
        self.reachable = self.reach(self.entries)

    # -- helpers ---------------------------------------------------------------

    def reach(self, start: Iterable[str]) -> frozenset[str]:
        """Every event type on a path from *start*, *start* included.

        A join's emissions count once all its event types are reached.
        """
        seen = set(start)
        pending = list(self.joined)
        todo = sorted(seen)
        while todo:
            self.follow(todo, seen)
            ready = [out for types, out in pending if types <= seen]
            pending = [join for join in pending if not join[0] <= seen]
            todo = sorted(frozenset().union(*ready) - seen)  # the joins now complete
            seen.update(todo)
        return frozenset(seen)

    def follow(self, todo: list[str], seen: set[str]) -> None:
        """Add to *seen* every event the free edges lead to from *todo*."""
        while todo:
            for following in self.free.get(todo.pop(), ()):
                if following not in seen:
                    seen.add(following)
                    todo.append(following)

    def converging(self, start: list[str]) -> list[str]:
        """*start* and the entry points that complete the joins it starts part of."""
        reached = self.reach(start)
        partial = [types for types in self.joins if types & reached and not types <= reached]
        partners = (b for b in self.begins if any(self.reach([b]) & types for types in partial))
        return sorted({*start, *partners})

    def handled(self) -> list[str]:
        return sorted(e for e, roles in self.handlers.items() if roles)

    def entry_roles(self, event_type: str) -> frozenset[str]:
        return frozenset(n for n, r in self.roles.items() if event_type in r.emits)

    # -- rules -----------------------------------------------------------------

    def no_entry_point(self) -> list[GraphFinding]:
        if self.entries:
            return []
        msg = (
            "no role declares an entry point (Role.emits) and no event is declared external,"
            " so no transaction can start"
        )
        return [_finding("no_entry_point", (), (), msg)]

    def unproduced(self) -> list[GraphFinding]:
        found = []
        for event in self.handled():
            if not self.emitters[event] and event not in self.external:
                msg = (
                    f"{event!r} is handled by {_names(self.handlers[event])} but no role"
                    " emits it; declare it in external_events if a service outside the"
                    " choreography produces it"
                )
                found.append(_finding("unproduced", [event], self.handlers[event], msg))
        return found

    def unreachable(self) -> list[GraphFinding]:
        if not self.entries:
            return []
        found = []
        for event in self.handled():
            if event in self.reachable or not self.emitters[event]:
                continue
            roles = self.handlers[event] | self.emitters[event]
            msg = (
                f"{event!r} is handled by {_names(self.handlers[event])} and emitted by"
                f" {_names(self.emitters[event])}, but no path from an entry point reaches it"
            )
            found.append(_finding("unreachable", [event], roles, msg))
        return found

    def join_unreachable(self) -> list[GraphFinding]:
        if not self.entries:
            return []
        found = []
        for types in self.joins:
            if not (missing := types - self.reachable) or missing == types:
                continue  # all reached, or none: then "unreachable" reports each
            roles = frozenset(n for n, r in self.roles.items() if types in r.joins)
            msg = (
                f"join {_names(types)} of {_names(roles)} waits for {_names(missing)}, which"
                " no path from an entry point reaches: it would wait forever"
            )
            found.append(_finding("join_unreachable", types, roles, msg))
        return found

    def unhandled(self) -> list[GraphFinding]:
        found = []
        produced = {e for e, roles in self.emitters.items() if roles} | self.external
        for event in sorted(produced - self.completion):
            if self.handlers.get(event):
                continue
            emitters = self.emitters.get(event, frozenset())
            source = _names(emitters) if emitters else "an external producer (external_events)"
            msg = (
                f"{event!r} is emitted by {source} but no role handles it and it is not a"
                " completion event: a transaction that publishes it goes no further"
            )
            found.append(_finding("unhandled", [event], emitters, msg))
        return found

    def completion_unreachable(self) -> list[GraphFinding]:
        if not self.entries:
            return []
        found = []
        for event in sorted(self.completion - self.reachable):
            roles = self.emitters.get(event, frozenset())
            msg = f"completion event {event!r} is on no path from an entry point"
            found.append(_finding("completion_unreachable", [event], roles, msg))
        return found

    def cannot_complete(self) -> list[GraphFinding]:
        # What sends an external event is not declared: an external producer may continue
        # any transaction, so with one that leads to completion no begin is reported.
        if self.reach(self.external) & self.completion:
            return []
        found = []
        for entry in sorted(self.begins):
            if self.reach(self.converging([entry])) & self.completion:
                continue
            roles = self.entry_roles(entry)
            msg = (
                f"a transaction started by {entry!r} (from {_names(roles)}) reaches no completion"
                f" event ({_names(self.completion)}): it neither completes nor compensates"
                " unless a deadline expires"
            )
            found.append(_finding("cannot_complete", [entry], roles, msg))
        return found

    def cycles(self) -> list[GraphFinding]:
        found = []
        done: set[str] = set()
        for event in sorted(self.edges):
            if event in done:
                continue
            component = {e for e in self.reach(self.edges[event]) if event in self.reach([e])}
            done |= component
            if not component:
                continue
            roles = self.cycle_roles(component)
            msg = (
                f"events {_names(component)} form a cycle through {_names(roles)}:"
                " a transaction could loop without end"
            )
            found.append(_finding("cycle", component, roles, msg))
        return found

    def cycle_roles(self, component: set[str]) -> frozenset[str]:
        return frozenset(
            name
            for name, role in self.roles.items()
            for handled, emitted in role.handles.items()
            if handled in component and emitted & component
        )

    def emits_after_completion(self) -> list[GraphFinding]:
        found = []
        for name, role in self.roles.items():
            for event in sorted(self.completion & role.handles.keys()):
                if emitted := role.handles[event]:
                    msg = (
                        f"{name!r} handles completion event {event!r} and may emit"
                        f" {_names(emitted)}, which participants refuse once the"
                        " transaction completed"
                    )
                    found.append(_finding("emits_after_completion", {event, *emitted}, [name], msg))
        return found

    def compensated_pivots(self) -> list[GraphFinding]:
        found = []
        for name, role in self.roles.items():
            for event in sorted(role.compensates & role.pivots):
                msg = (
                    f"{name!r} pivots on {event!r} and compensates it: a pivot's own"
                    " action is never compensated, so the compensation never runs"
                )
                found.append(_finding("compensated_pivot", [event], [name], msg))
        return found
