"""Drift: where a choreography's declared, registered and observed views differ (#753).

Each finding names a kind of :data:`DRIFT_KINDS`, the participant and the event types
involved, and says what differs. Without a declared view, the observed edges are
compared with the registered view.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from sagaz.choreography._observed import ObservedEdge
    from sagaz.choreography.protocol import Choreography
    from sagaz.choreography.registry import Manifest

__all__ = ["DRIFT_KINDS", "DriftFinding", "drift"]

#: Every kind of drift, in the order findings are reported.
DRIFT_KINDS = (
    "unregistered_role",
    "undeclared_participant",
    "handler_differs",
    "emission_differs",
    "digest_mismatch",
    "version_differs",
    "version_overlap",
    "undeclared_edge",
    "unregistered_edge",
)


class _Node(Protocol):
    @property
    def handles(self) -> Mapping[str, frozenset[str] | None]: ...
    @property
    def emits(self) -> frozenset[str]: ...
    @property
    def instances(self) -> tuple[Manifest, ...]: ...


class _View(Protocol):
    @property
    def nodes(self) -> Mapping[str, _Node]: ...


@dataclass(frozen=True)
class DriftFinding:
    """One difference between the views of a map."""

    kind: str
    participant: str
    events: tuple[str, ...]
    message: str

    def __str__(self) -> str:
        return f"[{self.kind}] {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "participant": self.participant,
            "events": list(self.events),
            "message": self.message,
        }


def drift(
    declared: Choreography | None, registered: _View, observed: Iterable[ObservedEdge]
) -> tuple[DriftFinding, ...]:
    """Every difference, in :data:`DRIFT_KINDS` order, then by participant and events."""
    found: list[DriftFinding] = []
    if declared is not None:
        found += _against_declared(declared, registered)
    found += _versions(declared, registered)
    found += _edges(declared, registered, observed)
    found.sort(key=lambda f: (DRIFT_KINDS.index(f.kind), f.participant, f.events))
    return tuple(found)


def _finding(kind: str, participant: str, events: Iterable[str], message: str) -> DriftFinding:
    return DriftFinding(kind, participant, tuple(sorted(events)), message)


def _against_declared(declared: Choreography, registered: _View) -> list[DriftFinding]:
    found: list[DriftFinding] = []
    roles_seen: set[str] = set()
    for participant, node in registered.nodes.items():
        role_name = declared.role_name(participant)
        if role_name is None:
            msg = f"{participant!r} is registered but plays no role of {declared.name!r}"
            found.append(_finding("undeclared_participant", participant, node.handles, msg))
            continue
        roles_seen.add(role_name)
        found += _handlers(participant, node, declared.roles[role_name].handles)
    for role in sorted(declared.roles.keys() - roles_seen):
        msg = f"role {role!r} is declared but no live instance registered it"
        found.append(_finding("unregistered_role", role, (), msg))
    return found


def _handlers(
    participant: str, node: _Node, declared: Mapping[str, frozenset[str]]
) -> list[DriftFinding]:
    found: list[DriftFinding] = []
    have, want = set(node.handles), set(declared)
    if have != want:
        missing, extra = sorted(want - have), sorted(have - want)
        msg = f"{participant!r} handles {sorted(have)}; its role declares {sorted(want)}"
        msg += f" (missing {missing}, extra {extra})"
        found.append(_finding("handler_differs", participant, have ^ want, msg))
    for kind in sorted(have & want):
        out = node.handles[kind]
        if out is not None and out != declared[kind]:
            msg = (
                f"{participant!r} emits {sorted(out)} on {kind!r}; its role declares"
                f" {sorted(declared[kind])}"
            )
            found.append(_finding("emission_differs", participant, [kind], msg))
    return found


def _versions(declared: Choreography | None, registered: _View) -> list[DriftFinding]:
    found: list[DriftFinding] = []
    for participant, node in registered.nodes.items():
        digests = _digests(node.instances)
        if declared is not None and declared.version in digests:
            digests[declared.version].add(declared.digest)
        for version, seen in sorted(digests.items()):
            if len(seen) > 1:
                msg = f"{participant!r}: version {version} runs with {len(seen)} different digests"
                found.append(_finding("digest_mismatch", participant, (), msg))
        if declared is not None and (other := sorted(set(digests) - {declared.version})):
            msg = f"{participant!r} runs definition {other}; declared is {declared.version}"
            found.append(_finding("version_differs", participant, (), msg))
        if len(digests) > 1:
            msg = f"{participant!r} runs definitions {sorted(digests)} at once (a rollout?)"
            found.append(_finding("version_overlap", participant, (), msg))
    return found


def _digests(instances: Iterable[Manifest]) -> dict[str, set[str]]:
    """Each definition version the instances run, mapped to its digests."""
    digests: dict[str, set[str]] = {}
    for manifest in instances:
        if manifest.definition_version is not None:
            digests.setdefault(manifest.definition_version, set()).add(
                manifest.definition_digest or ""
            )
    return digests


def _edges(
    declared: Choreography | None, registered: _View, observed: Iterable[ObservedEdge]
) -> list[DriftFinding]:
    found: list[DriftFinding] = []
    for edge in observed:
        node = registered.nodes.get(edge.participant)
        where = "an entry point" if edge.handled is None else f"on {edge.handled!r}"
        events = [e for e in (edge.handled, edge.emitted) if e is not None]
        if node is None:
            msg = f"{edge.participant!r} was seen emitting {edge.emitted!r} {where} but is not registered"
            found.append(_finding("unregistered_edge", edge.participant, events, msg))
        if not _allowed(declared, node, edge):
            against = "declared" if declared is not None else "registered"
            msg = f"{edge.participant!r} was seen emitting {edge.emitted!r} {where}, which is not {against}"
            found.append(_finding("undeclared_edge", edge.participant, events, msg))
    return found


def _allowed(declared: Choreography | None, node: _Node | None, edge: ObservedEdge) -> bool:
    if declared is not None:
        role_name = declared.role_name(edge.participant)
        if role_name is None:
            return False
        role = declared.roles[role_name]
        handles: Mapping[str, frozenset[str] | None] = role.handles
        entries = role.emits
    elif node is not None:
        handles, entries = node.handles, node.emits
    else:
        return True  # nothing to compare with: reported as unregistered
    if edge.handled is None:
        return edge.emitted in entries or (not entries and declared is None)
    if edge.handled not in handles:
        return False
    out = handles[edge.handled]
    return out is None or edge.emitted in out
