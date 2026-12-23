"""The observed view of a choreography's map: the edges a tracker saw (#753).

A participant that handles an event of type ``e`` and emits one of type ``t`` publishes
it with ``source`` its name and ``causation_id`` the handled event's id. A tracker sees
both, so it knows the edge ``participant: e -> t``. An event without a cause is an entry
point: ``participant: -> t``. The library's control events are not edges.

The tracker keeps the type of the last events it saw by id (bounded), counts each edge
and the time it last saw it, and publishes an :class:`Observation` to the registry, so
that a map built anywhere has what really happens next to what is declared and
registered.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sagaz.choreography.events import COMPENSATE, COMPENSATED, PARTICIPANT, PIVOTED, Event
from sagaz.core.storage.saga_log._model import RECOVERY_EVENTS

__all__ = ["EdgeRecorder", "Observation", "ObservedEdge", "merge"]

#: Event types the library publishes itself: never edges of the map.
LIBRARY_EVENTS = frozenset({COMPENSATE, COMPENSATED, PIVOTED, PARTICIPANT}) | RECOVERY_EVENTS
#: How many event ids a recorder remembers the type of, to resolve causes.
REMEMBERED = 100_000


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ObservedEdge:
    """``participant`` handled ``handled`` and emitted ``emitted`` (``handled`` is
    ``None`` for an entry point), ``count`` times, last at ``last_seen``."""

    participant: str
    handled: str | None
    emitted: str
    count: int
    last_seen: datetime

    @property
    def key(self) -> tuple[str, str | None, str]:
        return (self.participant, self.handled, self.emitted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant": self.participant,
            "handled": self.handled,
            "emitted": self.emitted,
            "count": self.count,
            "last_seen": self.last_seen.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ObservedEdge:
        return cls(
            data["participant"],
            data.get("handled"),
            data["emitted"],
            int(data["count"]),
            datetime.fromisoformat(data["last_seen"]),
        )


@dataclass(frozen=True)
class Observation:
    """What one tracker instance saw of a choreography, published at ``heartbeat_at``."""

    choreography: str
    instance: str
    edges: tuple[ObservedEdge, ...]
    heartbeat_at: datetime = field(default_factory=_now)
    ttl: float = 90.0

    def live(self, now: datetime) -> bool:
        return now < self.heartbeat_at + timedelta(seconds=self.ttl)

    def to_dict(self) -> dict[str, Any]:
        return {
            "choreography": self.choreography,
            "instance": self.instance,
            "edges": [edge.to_dict() for edge in self.edges],
            "heartbeat_at": self.heartbeat_at.isoformat(),
            "ttl": self.ttl,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Observation:
        return cls(
            data["choreography"],
            data["instance"],
            tuple(ObservedEdge.from_dict(edge) for edge in data.get("edges", ())),
            datetime.fromisoformat(data["heartbeat_at"]),
            float(data.get("ttl", 90.0)),
        )


def merge(observations: Iterable[Observation]) -> list[ObservedEdge]:
    """The edges of every observation: counts added, the latest ``last_seen`` kept."""
    found: dict[tuple[str, str | None, str], ObservedEdge] = {}
    for observation in observations:
        for edge in observation.edges:
            seen = found.get(edge.key)
            if seen is None:
                found[edge.key] = edge
            else:
                found[edge.key] = ObservedEdge(
                    *edge.key, seen.count + edge.count, max(seen.last_seen, edge.last_seen)
                )
    return sorted(found.values(), key=lambda e: (e.participant, e.handled or "", e.emitted))


class EdgeRecorder:
    """The edges seen by one tracker: what :meth:`note` was given."""

    def __init__(self, remembered: int = REMEMBERED) -> None:
        self._types: OrderedDict[str, str] = OrderedDict()
        self._remembered = remembered
        self._edges: dict[tuple[str, str | None, str], ObservedEdge] = {}

    def note(self, event: Event, now: datetime | None = None) -> None:
        """Count *event*'s edge, if it is a participant's business event with a known cause."""
        if event.event_type in LIBRARY_EVENTS:
            return
        self._types[event.event_id] = event.event_type
        self._types.move_to_end(event.event_id)
        while len(self._types) > self._remembered:
            self._types.popitem(last=False)
        if not event.source:
            return
        if event.causation_id is None:
            handled = None
        elif (handled := self._types.get(event.causation_id)) is None:
            return  # its cause is older than what is remembered, or was not seen
        key = (event.source, handled, event.event_type)
        seen = self._edges.get(key)
        count = 1 if seen is None else seen.count + 1
        self._edges[key] = ObservedEdge(*key, count, now or _now())

    def edges(self) -> list[ObservedEdge]:
        return merge([Observation("", "", tuple(self._edges.values()))])
