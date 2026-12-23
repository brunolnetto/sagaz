"""Compatibility between two releases of a choreography's protocol (#758, ADR-044 section 4).

A change is classified by whether it alters what an existing participant must do:

- **patch**: descriptions only; any rollout order.
- **minor**: additive changes an older participant can ignore (a new role, a new handler,
  a new emitted or entry-point event type, a new event type that is not a completion
  event, a rename declared with ``formerly``); deploy consumers before producers.
- **major**: anything that changes an existing obligation (removing an event type, a
  handler, an emission or an entry point; changing the completion events; adding or
  removing a compensation or a pivot; removing a role, which a rename without
  ``formerly`` is; removing a ``formerly`` entry); every replica of the affected
  participants moves together, or the new protocol runs under a new name.

:func:`release_diff` lists every change with its class, the class the version bump
declares, and the graph findings (#756) the release introduces. A release is sound when
the bump declares at least the class of its largest change and it adds no graph defect.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

import sagaz.choreography._protocol_checks as checks
from sagaz.choreography._protocol_graph import GraphFinding
from sagaz.choreography._protocol_joins import keys as join_keys
from sagaz.core.exceptions import SagaDefinitionError

PATCH, MINOR, MAJOR = "patch", "minor", "major"
#: The classes, from the least to the most demanding.
LEVELS = (PATCH, MINOR, MAJOR)
#: Each kind of change, with its class, in the order changes are reported.
CHANGES = {
    "role_removed": MAJOR,
    "formerly_removed": MAJOR,
    "completion_changed": MAJOR,
    "event_removed": MAJOR,
    "handler_removed": MAJOR,
    "emission_removed": MAJOR,
    "entry_point_removed": MAJOR,
    "compensation_added": MAJOR,
    "compensation_removed": MAJOR,
    "pivot_added": MAJOR,
    "pivot_removed": MAJOR,
    "join_added": MAJOR,
    "join_removed": MAJOR,
    "role_added": MINOR,
    "role_renamed": MINOR,
    "formerly_added": MINOR,
    "event_added": MINOR,
    "handler_added": MINOR,
    "emission_added": MINOR,
    "entry_point_added": MINOR,
    "description_changed": PATCH,
}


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
    @property
    def formerly(self) -> frozenset[str]: ...
    @property
    def description(self) -> str: ...


class Choreography(Protocol):
    """What the diff reads of a ``protocol.Choreography`` (no import: no cycle)."""

    @property
    def name(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def completion_events(self) -> frozenset[str]: ...
    @property
    def roles(self) -> Mapping[str, _Role]: ...
    @property
    def event_types(self) -> frozenset[str]: ...
    def check_graph(self, *, external_events: Iterable[str] = ()) -> tuple[GraphFinding, ...]: ...


@dataclass(frozen=True)
class ProtocolChange:
    """One difference between two releases. ``level`` is ``"patch"``, ``"minor"`` or
    ``"major"``; ``kind`` one of ``CHANGES``; ``roles`` and ``events`` are sorted."""

    level: str
    kind: str
    roles: tuple[str, ...]
    events: tuple[str, ...]
    message: str

    def __str__(self) -> str:
        return f"[{self.level}] {self.message}"


@dataclass(frozen=True)
class ReleaseDiff:
    """What changed from *previous* to *current*, and whether the version says so."""

    name: str
    previous: str
    current: str
    changes: tuple[ProtocolChange, ...]
    findings: tuple[GraphFinding, ...]

    @property
    def required(self) -> str | None:
        """The class of the largest change; ``None`` when nothing changed."""
        levels = {change.level for change in self.changes}
        return next((level for level in reversed(LEVELS) if level in levels), None)

    @property
    def declared(self) -> str | None:
        """The class the version bump declares; ``None`` for the same version (or lower)."""
        old, new = _core(self.previous), _core(self.current)
        if new <= old:
            return None
        return LEVELS[2 - next(i for i in range(3) if new[i] != old[i])]

    @property
    def problems(self) -> tuple[str, ...]:
        """Why the release is not sound; empty when it is."""
        found = []
        if _core(self.current) < _core(self.previous):
            found.append(f"the version goes back from {self.previous} to {self.current}")
        elif _rank(self.declared) < _rank(self.required):
            bump = f"a {self.declared} release" if self.declared else "the same version"
            found.append(
                f"{self.previous} -> {self.current} is {bump}, but the protocol has a"
                f" {self.required} change"
            )
        found += [f"new graph defect {finding}" for finding in self.findings]
        return tuple(found)

    @property
    def ok(self) -> bool:
        return not self.problems

    def __str__(self) -> str:
        lines = [f"choreography {self.name!r} {self.previous} -> {self.current}:"]
        lines += [f"- {change}" for change in self.changes] or ["- no protocol change"]
        lines += [f"! {problem}" for problem in self.problems]
        return "\n".join(lines)


class ChoreographyReleaseError(SagaDefinitionError):
    """``Choreography.check_release()`` found the release unsound; :attr:`diff` says why."""

    def __init__(self, diff: ReleaseDiff) -> None:
        self.diff = diff
        super().__init__(str(diff))


def _core(version: str) -> tuple[int, int, int]:
    match = checks.SEMVER.fullmatch(version)
    assert match is not None  # checked when the choreography was built
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _rank(level: str | None) -> int:
    return -1 if level is None else LEVELS.index(level)


def release_diff(
    previous: Choreography, current: Choreography, external_events: Iterable[str] = ()
) -> ReleaseDiff:
    """Every change from *previous* to *current*, sorted by class then kind.

    Raises:
        SagaDefinitionError: the two have different names: a major migration under a new
            name is a new choreography, with no previous release (ADR-044).
    """
    if previous.name != current.name:
        msg = (
            f"cannot compare choreography {current.name!r} with {previous.name!r}: a new name"
            " is a new choreography, released on its own"
        )
        raise SagaDefinitionError(msg)
    external = tuple(external_events)
    changes = _Diff(previous, current).changes()
    changes.sort(key=lambda c: (list(CHANGES).index(c.kind), c.roles, c.events))
    before = {(f.rule, f.events) for f in previous.check_graph(external_events=external)}
    findings = tuple(
        f for f in current.check_graph(external_events=external) if (f.rule, f.events) not in before
    )
    return ReleaseDiff(current.name, previous.version, current.version, tuple(changes), findings)


def _names(values: Iterable[str]) -> str:
    return ", ".join(repr(value) for value in sorted(values))


class _Diff:
    def __init__(self, previous: Choreography, current: Choreography) -> None:
        self.old, self.new = previous, current
        self.found: list[ProtocolChange] = []

    def add(self, kind: str, roles: Iterable[str], events: Iterable[str], message: str) -> None:
        change = ProtocolChange(
            CHANGES[kind], kind, tuple(sorted(roles)), tuple(sorted(events)), message
        )
        self.found.append(change)

    def changes(self) -> list[ProtocolChange]:
        self.choreography()
        for name in sorted(self.old.roles.keys() | self.new.roles.keys()):
            self.role(name)
        return self.found

    def choreography(self) -> None:
        old, new = self.old, self.new
        if old.description != new.description:
            self.add("description_changed", (), (), "the choreography's description changed")
        if old.completion_events != new.completion_events:
            msg = (
                f"completion events change from [{_names(old.completion_events)}] to"
                f" [{_names(new.completion_events)}]"
            )
            self.add("completion_changed", (), old.completion_events ^ new.completion_events, msg)
        for event in sorted(old.event_types - new.event_types):
            self.add("event_removed", (), [event], f"event type {event!r} is removed")
        for event in sorted(new.event_types - old.event_types):
            self.add("event_added", (), [event], f"event type {event!r} is added")

    def role(self, name: str) -> None:
        old, new = self.old.roles.get(name), self.new.roles.get(name)
        if old is not None and new is not None:
            self.compare(name, old, new, old.formerly)
        elif old is not None:
            successor = next((n for n, r in self.new.roles.items() if name in r.formerly), None)
            if successor is None:
                msg = f"role {name!r} is removed (a rename declares the old name in formerly)"
                self.add("role_removed", [name], (), msg)
            else:
                msg = f"role {name!r} is renamed {successor!r}, declared with formerly"
                self.add("role_renamed", [name, successor], (), msg)
                new = self.new.roles[successor]
                self.compare(successor, old, new, old.formerly | {name})
        elif new is not None and not any(n in self.old.roles for n in new.formerly):
            self.add(
                "role_added", [name], new.handles.keys() | new.emits, f"role {name!r} is added"
            )

    def compare(self, name: str, old: _Role, new: _Role, former: frozenset[str]) -> None:
        if old.description != new.description:
            self.add("description_changed", [name], (), f"the description of {name!r} changed")
        self.sets(name, "formerly", former, new.formerly, "former name")
        self.sets(name, "handler", old.handles.keys(), new.handles.keys(), "handler of")
        self.sets(name, "entry_point", old.emits, new.emits, "entry point")
        self.sets(name, "compensation", old.compensates, new.compensates, "compensation of")
        self.sets(name, "pivot", old.pivots, new.pivots, "pivot on")
        self.sets(name, "join", join_keys(old.joins), join_keys(new.joins), "join")
        for handled in sorted(old.handles.keys() & new.handles.keys()):
            what = f"its handler of {handled!r} emitting"
            self.sets(name, "emission", old.handles[handled], new.handles[handled], what, handled)

    def sets(
        self,
        name: str,
        kind: str,
        old: Iterable[str],
        new: Iterable[str],
        what: str,
        handled: str | None = None,
    ) -> None:
        before, after = set(old), set(new)
        context = [] if handled is None else [handled]
        for change, values in (("removed", before - after), ("added", after - before)):
            for value in sorted(values):
                events = context if kind == "formerly" else [*context, value]
                msg = f"{name!r}: {what} {value!r} is {change}"
                self.add(f"{kind}_{change}", [name], events, msg)
