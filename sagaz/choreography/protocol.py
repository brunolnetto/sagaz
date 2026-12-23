"""The protocol of a choreography, declared once and shared by its participants (#626).

A :class:`Choreography` is the blueprint of ADR-044: which event types exist, which
participant (a :class:`Role`) handles, emits, compensates and pivots on each of them, and
which events end a transaction. Every service imports the same object, for example from a
shared package, so that what every participant must agree on is written once.

It is data only: frozen, hashable, serializable with :meth:`Choreography.to_dict` and
:meth:`Choreography.from_dict`, and identified by a :attr:`Choreography.digest` of its
canonical form. It carries the **protocol** layer of #626, never local policy (retries,
timeouts, the state backend, listeners), and it imports no bus extra.

Construction checks that the definition is well formed: names, event types, and that a
role compensates or pivots only on events it handles. Whether the graph is sound (every
handled event is produced, every transaction can reach a completion event) is checked on
demand, with :meth:`Choreography.check_graph` and :meth:`Choreography.validate` (#756).
An engine built with ``choreography=`` enforces each role on its participants (#757) and
stamps the events it publishes with :attr:`Choreography.stamp`; two releases are compared
with :meth:`Choreography.release_diff` and :meth:`Choreography.check_release` (#758).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import cast

import sagaz.choreography._protocol_checks as checks
import sagaz.choreography._protocol_diff as diff
import sagaz.choreography._protocol_graph as graph
import sagaz.choreography._stamp as _stamp
from sagaz.choreography._protocol_checks import (
    CONTROL_EVENTS,
    KIND,
    SCHEMA_VERSION,
    check_event_type,
)
from sagaz.choreography._protocol_role import Role
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.canonical import canonical_value

__all__ = [
    "CHANGE_KINDS",
    "CONTROL_EVENTS",
    "GRAPH_RULES",
    "KIND",
    "SCHEMA_VERSION",
    "Choreography",
    "ChoreographyGraphError",
    "ChoreographyReleaseError",
    "GraphFinding",
    "ProtocolChange",
    "ReleaseDiff",
    "Role",
    "check_event_type",
]

GraphFinding = graph.GraphFinding
#: The rules of :meth:`Choreography.check_graph`, in the order findings are reported.
GRAPH_RULES = graph.RULES
ChoreographyGraphError = graph.ChoreographyGraphError
ProtocolChange = diff.ProtocolChange
ReleaseDiff = diff.ReleaseDiff
ChoreographyReleaseError = diff.ChoreographyReleaseError
#: Each kind of :class:`ProtocolChange`, mapped to its class (``"patch"``, ``"minor"``,
#: ``"major"``), in the order :meth:`Choreography.release_diff` reports them.
CHANGE_KINDS = MappingProxyType(diff.CHANGES)


@dataclass(frozen=True, init=False, eq=False)
class Choreography:
    """The protocol every participant of a choreography shares (#626, ADR-044).

    Parameters
    ----------
    name:
        The choreography's name, for example ``"checkout"``.
    roles:
        Each participant's name mapped to its :class:`Role`.
    completion_events:
        The event types that end a transaction successfully: every participant forgets
        the transaction when one of them is published.
    version:
        A semantic version (``MAJOR.MINOR.PATCH``). Participants may differ in minor and
        patch during a rollout, never in major; :meth:`check_release` checks that the
        version says how much the protocol changed (#758).
    description:
        Free text for people. It changes the digest, not an obligation.

    Two definitions are equal when every field is, and then share their :attr:`digest`.
    """

    name: str
    version: str
    completion_events: frozenset[str]
    roles: Mapping[str, Role]
    description: str

    def __init__(
        self,
        name: str,
        *,
        roles: Mapping[str, Role],
        completion_events: Iterable[str],
        version: str = "1.0.0",
        description: str = "",
    ) -> None:
        checked = _roles(roles)
        ending = checks.event_types("completion_events", completion_events)
        if not ending:
            msg = "completion_events must name at least one event type: one ends a transaction"
            raise checks.fail(msg)
        known = frozenset().union(*(role.event_types for role in checked.values()))
        if unknown := sorted(ending - known):
            msg = f"completion_events names {unknown}, which no role handles or emits"
            raise checks.fail(msg)
        object.__setattr__(self, "name", checks.participant_name("name", name))
        object.__setattr__(self, "version", checks.semver(version))
        object.__setattr__(self, "completion_events", ending)
        object.__setattr__(self, "roles", checked)
        object.__setattr__(self, "description", checks.text_field(description))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Choreography):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __hash__(self) -> int:
        return hash(self.digest)

    # ------------------------------------------------------------------
    # Reading the protocol
    # ------------------------------------------------------------------

    @property
    def major(self) -> int:
        """The major of :attr:`version`: participants must share it."""
        return int(self.version.split(".", 1)[0])

    @property
    def stamp(self) -> str:
        """``"<name>@<version>"``: what an engine bound to it stamps on events (#758)."""
        return _stamp.stamp(self.name, self.version)

    @property
    def event_types(self) -> frozenset[str]:
        """Every event type the choreography declares."""
        return frozenset().union(*(role.event_types for role in self.roles.values()))

    def handlers_of(self, event_type: str) -> frozenset[str]:
        """The roles that handle *event_type*."""
        return frozenset(name for name, role in self.roles.items() if event_type in role.handles)

    def emitters_of(self, event_type: str) -> frozenset[str]:
        """The roles that may emit *event_type*, as an entry point or from a handler."""
        return frozenset(name for name, role in self.roles.items() if event_type in role.emitted)

    @cached_property
    def convergent_entries(self) -> frozenset[str]:
        """Entry points that start part of a join only: each keeps its own claim (#1034).

        Two participants may then ``begin()`` the same correlation id, one per entry
        point, on one shared participant state; alternative entry points may not.
        """
        return graph.convergent_entries(self)

    def role_name(self, participant: str) -> str | None:
        """The role a participant named *participant* plays, by its current or a former name."""
        if participant in self.roles:
            return participant
        return next((n for n, r in self.roles.items() if participant in r.formerly), None)

    # ------------------------------------------------------------------
    # Checking the graph (#756)
    # ------------------------------------------------------------------

    def check_graph(self, *, external_events: Iterable[str] = ()) -> tuple[GraphFinding, ...]:
        """Every defect of the event graph, empty when it is sound.

        *external_events* are event types produced outside the choreography (a service
        that does not use sagaz, a webhook): they count as produced and as entry points.
        The findings come in the order of ``sagaz.choreography.protocol.GRAPH_RULES``.
        """
        return graph.check_graph(self, external_events)

    def validate(self, *, external_events: Iterable[str] = ()) -> None:
        """Raise :class:`ChoreographyGraphError`, listing every finding, unless sound."""
        if findings := self.check_graph(external_events=external_events):
            raise ChoreographyGraphError(self.name, findings)

    # ------------------------------------------------------------------
    # Comparing releases (#758)
    # ------------------------------------------------------------------

    def release_diff(
        self, previous: Choreography, *, external_events: Iterable[str] = ()
    ) -> ReleaseDiff:
        """What changed since *previous*, each change classed patch, minor or major.

        The diff also says which class the version bump declares, and which graph
        findings this release adds (*external_events* as for :meth:`check_graph`).
        A different ``name`` is refused: a new name is a new choreography.
        """
        return diff.release_diff(previous, self, external_events)

    def check_release(self, previous: Choreography, *, external_events: Iterable[str] = ()) -> None:
        """Raise :class:`ChoreographyReleaseError` unless this is a sound release of *previous*.

        Sound: the version does not go back, its bump declares at least the class of the
        largest change (the same version only for no change), and no graph finding is new.
        """
        found = self.release_diff(previous, external_events=external_events)
        if not found.ok:
            raise ChoreographyReleaseError(found)

    # ------------------------------------------------------------------
    # Serialization and identity
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, object]:
        """The definition as plain, canonical data: sorted, versioned with ``schema``."""
        data = {
            "schema": SCHEMA_VERSION,
            "kind": KIND,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "completion_events": sorted(self.completion_events),
            "roles": {name: role.to_dict() for name, role in self.roles.items()},
        }
        return cast("dict[str, object]", canonical_value(data))

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Choreography:
        """The definition :meth:`to_dict` wrote, checked as on construction."""
        checks.header(checks.mapping("choreography", data))
        roles = {
            checks.participant_name("each name of roles", name): _role_from(name, role)
            for name, role in checks.mapping("roles", data["roles"]).items()
        }
        return cls(
            cast("str", data["name"]),  # checked by the constructor
            roles=roles,
            completion_events=checks.texts(data, "completion_events"),
            version=cast("str", data["version"]),
            description=checks.text_field(data.get("description", "")),
        )

    def canonical_bytes(self) -> bytes:
        """The bytes :attr:`digest` hashes: JSON of :meth:`to_dict`, sorted keys, UTF-8."""
        return checks.encode(self.to_dict())

    @cached_property
    def digest(self) -> str:
        """``sha256:<hex>`` of :meth:`canonical_bytes`, the same in every process."""
        return "sha256:" + hashlib.sha256(self.canonical_bytes()).hexdigest()


def _roles(value: object) -> Mapping[str, Role]:
    roles: dict[str, Role] = {}
    for name, role in checks.mapping("roles", value).items():
        checked = checks.participant_name("each name of roles", name)
        if not isinstance(role, Role):
            msg = f"roles[{checked!r}] must be a Role, not {type(role).__name__} {role!r}"
            raise checks.fail(msg)
        roles[checked] = role
    if not roles:
        msg = "roles must declare at least one participant"
        raise checks.fail(msg)
    _former_names(roles)
    return MappingProxyType(dict(sorted(roles.items())))


def _role_from(name: object, data: object) -> Role:
    try:
        return Role.from_dict(
            cast("Mapping[str, object]", checks.mapping(f"roles[{name!r}]", data))
        )
    except SagaDefinitionError as exc:
        msg = f"roles[{name!r}]: {exc}"
        raise SagaDefinitionError(msg) from exc


def _former_names(roles: Mapping[str, Role]) -> None:
    """A former name is no other role's name, current or former (ADR-044, section 7)."""
    owner: dict[str, str] = {}
    for name, role in roles.items():
        for former in sorted(role.formerly):
            if former in roles:
                msg = f"roles[{name!r}].formerly names {former!r}, the name of another role"
                raise checks.fail(msg)
            if former in owner:
                msg = f"{former!r} is a former name of both {owner[former]!r} and {name!r}"
                raise checks.fail(msg)
            owner[former] = name
