"""The map of a choreography across services: declared, registered, observed (#753).

Three views of the same map, each a :class:`MapView` of participants:

| View | From | Answers |
|---|---|---|
| ``declared`` | the shared ``Choreography`` | what the choreography should be |
| ``registered`` | the live manifests in the registry (#752) | what is deployed now, where |
| ``observed`` | the edges trackers saw (``participant: handled -> emitted``) | what happens |

:func:`load_map` reads the registered and observed views from a ``ManifestRegistry``,
and takes the declared view from the ``Choreography`` given, else from the definitions
the engines published. :meth:`ChoreographyMap.cycles` checks each view for cycles across
services; :meth:`ChoreographyMap.drift` lists where the views differ
(:data:`DRIFT_KINDS`). ``sagaz choreography map`` and the monitor's
``/api/v1/choreographies/{name}/map`` show it (#754).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sagaz.choreography._protocol_graph as graph
from sagaz.choreography._map_drift import DRIFT_KINDS, DriftFinding, drift
from sagaz.choreography._observed import ObservedEdge

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Choreography
    from sagaz.choreography.registry import Manifest, ManifestRegistry

__all__ = [
    "DRIFT_KINDS",
    "VIEWS",
    "ChoreographyMap",
    "DriftFinding",
    "MapNode",
    "MapView",
    "load_map",
]

#: The views of a map, in the order they are shown.
VIEWS = ("declared", "registered", "observed")


@dataclass(frozen=True)
class MapNode:
    """One participant in one view.

    ``handles`` maps each handled event type to what its handler emits (``None``: not
    declared); ``emits`` are its entry points. ``instances`` are the live manifests
    behind it, in the registered view.
    """

    participant: str
    handles: Mapping[str, frozenset[str] | None]
    emits: frozenset[str] = frozenset()
    compensates: frozenset[str] = frozenset()
    pivots: frozenset[str] = frozenset()
    joins: frozenset[frozenset[str]] = frozenset()
    instances: tuple[Manifest, ...] = ()

    @property
    def services(self) -> list[str]:
        return sorted({m.service for m in self.instances})

    def to_dict(self, now: datetime) -> dict[str, Any]:
        data: dict[str, Any] = {
            "handles": {
                k: None if v is None else sorted(v) for k, v in sorted(self.handles.items())
            },
            "emits": sorted(self.emits),
            "compensates": sorted(self.compensates),
            "pivots": sorted(self.pivots),
            "joins": sorted(sorted(j) for j in self.joins),
        }
        if self.instances:
            data["instances"] = [_instance(m, now) for m in self.instances]
        return data


def _instance(manifest: Manifest, now: datetime) -> dict[str, Any]:
    return {
        "service": manifest.service,
        "instance": manifest.instance,
        "sagaz_version": manifest.sagaz_version,
        "definition_version": manifest.definition_version,
        "definition_digest": manifest.definition_digest,
        "started_at": manifest.started_at.isoformat(),
        "heartbeat_at": manifest.heartbeat_at.isoformat(),
        "age_seconds": round(manifest.age(now), 3),
    }


@dataclass(frozen=True)
class MapView:
    """The participants of one view, and the events that complete a transaction."""

    name: str
    nodes: Mapping[str, MapNode]
    completion_events: frozenset[str] = frozenset()

    def edges(self) -> list[tuple[str, str | None, str]]:
        """``(participant, handled, emitted)``; ``handled`` is ``None`` for an entry point."""
        found: list[tuple[str, str | None, str]] = []
        for name, node in sorted(self.nodes.items()):
            found += [(name, None, e) for e in sorted(node.emits)]
            for handled, out in sorted(node.handles.items()):
                found += [(name, handled, e) for e in sorted(out or ())]
        return found

    def cycles(self) -> tuple[graph.GraphFinding, ...]:
        """The cycles of this view: events that lead back to themselves, across services."""
        return tuple(f for f in graph.check_graph(_Graphed(self)) if f.rule == "cycle")

    def to_mermaid(self, direction: str = "LR") -> str:
        """The view as a Mermaid flowchart, as ``engine.to_mermaid()`` draws one (#565)."""
        from sagaz.choreography._diagram import choreography_mermaid

        drawn = [_Drawn(node) for node in self.nodes.values()]
        return choreography_mermaid(
            drawn,
            completion_events=self.completion_events,
            direction=direction,
        )


class _GraphedRole:
    def __init__(self, node: MapNode) -> None:
        self.handles = {k: v or frozenset() for k, v in node.handles.items()}
        self.emits, self.compensates = node.emits, node.compensates
        self.pivots, self.joins = node.pivots, node.joins


class _Graphed:
    """A view, as the graph checks read a ``Choreography``."""

    def __init__(self, view: MapView) -> None:
        self.roles = {name: _GraphedRole(node) for name, node in view.nodes.items()}
        self.completion_events = view.completion_events
        self.event_types = frozenset(
            {e for r in self.roles.values() for e in (*r.handles, *r.emits)}
            | {e for r in self.roles.values() for out in r.handles.values() for e in out}
        )

    def handlers_of(self, event_type: str) -> frozenset[str]:
        return frozenset(n for n, r in self.roles.items() if event_type in r.handles)

    def emitters_of(self, event_type: str) -> frozenset[str]:
        return frozenset(
            n
            for n, r in self.roles.items()
            if event_type in r.emits or any(event_type in out for out in r.handles.values())
        )


class _Drawn:
    """A node, as the diagram reads a ``ChoreographedSaga``."""

    def __init__(self, node: MapNode) -> None:
        self.name = node.participant
        self._handlers = dict.fromkeys(node.handles)
        self._compensators = dict.fromkeys(node.compensates)
        self._pivots = set(node.pivots)
        self._declared = node.handles

    def emits(self, event_type: str) -> frozenset[str] | None:
        return self._declared.get(event_type)


@dataclass(frozen=True)
class ChoreographyMap:
    """The three views of a choreography's map, read at ``generated_at``."""

    name: str
    declared: MapView | None
    registered: MapView
    observed: MapView
    definition: Choreography | None = None
    observed_edges: tuple[ObservedEdge, ...] = ()
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def view(self, name: str) -> MapView | None:
        """The view named *name*, one of :data:`VIEWS`."""
        if name not in VIEWS:
            msg = f"view must be one of {list(VIEWS)}, not {name!r}"
            raise ValueError(msg)
        return {"declared": self.declared, "registered": self.registered}.get(name, self.observed)

    def cycles(self) -> dict[str, tuple[graph.GraphFinding, ...]]:
        """The cycles of each view present, by view."""
        views = {name: self.view(name) for name in VIEWS}
        return {name: view.cycles() for name, view in views.items() if view is not None}

    def drift(self) -> tuple[DriftFinding, ...]:
        """Where the views differ, in :data:`DRIFT_KINDS` order."""
        return drift(self.definition, self.registered, self.observed_edges)

    def to_dict(self) -> dict[str, Any]:
        """The map as plain data, with each instance's freshness and each edge's last sighting."""
        now = self.generated_at
        views: dict[str, Any] = {}
        for name in VIEWS:
            view = self.view(name)
            if view is not None:
                views[name] = {p: n.to_dict(now) for p, n in sorted(view.nodes.items())}
        return {
            "name": self.name,
            "generated_at": now.isoformat(),
            "definition": None
            if self.definition is None
            else {"version": self.definition.version, "digest": self.definition.digest},
            "views": views,
            "observed_edges": [e.to_dict() for e in self.observed_edges],
            "cycles": {
                name: [str(f) for f in found] for name, found in self.cycles().items() if found
            },
            "drift": [f.to_dict() for f in self.drift()],
        }


# ----------------------------------------------------------------------
# Building the views
# ----------------------------------------------------------------------


def declared_view(choreography: Choreography) -> MapView:
    """The declared view: one node per role."""
    nodes = {
        name: MapNode(
            name,
            dict(role.handles),
            role.emits,
            role.compensates,
            role.pivots,
            getattr(role, "joins", frozenset()),
        )
        for name, role in choreography.roles.items()
    }
    return MapView("declared", nodes, choreography.completion_events)


def registered_view(manifests: Iterable[Manifest], completion: frozenset[str]) -> MapView:
    """The registered view: one node per participant, merging its live instances."""
    by_participant: dict[str, list[Manifest]] = {}
    for manifest in manifests:
        by_participant.setdefault(manifest.participant, []).append(manifest)
    nodes = {name: _merged(name, found) for name, found in sorted(by_participant.items())}
    return MapView("registered", nodes, completion)


def _merged(name: str, manifests: list[Manifest]) -> MapNode:
    handles: dict[str, frozenset[str] | None] = {}
    for manifest in manifests:
        for kind, out in manifest.handles.items():
            known = handles.get(kind)
            handles[kind] = out if known is None else known | (out or frozenset())
    return MapNode(
        name,
        handles,
        frozenset().union(*(m.emits for m in manifests)),
        frozenset().union(*(m.compensates for m in manifests)),
        frozenset().union(*(m.pivots for m in manifests)),
        frozenset().union(*(m.joins for m in manifests)),
        tuple(sorted(manifests, key=lambda m: m.key)),
    )


def observed_view(edges: Iterable[ObservedEdge], completion: frozenset[str]) -> MapView:
    """The observed view: what each participant was seen to handle and emit."""
    handles: dict[str, dict[str, set[str]]] = {}
    entries: dict[str, set[str]] = {}
    for edge in edges:
        if edge.handled is None:
            entries.setdefault(edge.participant, set()).add(edge.emitted)
        else:
            handles.setdefault(edge.participant, {}).setdefault(edge.handled, set()).add(
                edge.emitted
            )
    nodes = {
        name: MapNode(
            name,
            {k: frozenset(v) for k, v in handles.get(name, {}).items()},
            frozenset(entries.get(name, ())),
        )
        for name in sorted(handles.keys() | entries.keys())
    }
    return MapView("observed", nodes, completion)


async def load_map(
    registry: ManifestRegistry, name: str, declared: Choreography | None = None
) -> ChoreographyMap:
    """The map of choreography *name*, read from *registry*.

    The declared view is *declared*, else the newest definition the live engines
    published (by version), else absent.
    """
    manifests = await registry.manifests(name)
    definition = declared or await registry.definition(name, manifests)
    completion = frozenset() if definition is None else definition.completion_events
    edges = tuple(await registry.observed(name))
    return ChoreographyMap(
        name,
        None if definition is None else declared_view(definition),
        registered_view(manifests, completion),
        observed_view(edges, completion),
        definition,
        edges,
        registry.clock(),
    )
