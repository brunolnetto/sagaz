"""A participant's :class:`Role` in a choreography's protocol (#626, #1034).

Re-exported by :mod:`sagaz.choreography.protocol`, where it is documented with the
:class:`~sagaz.choreography.protocol.Choreography` it belongs to.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import cast

import sagaz.choreography._protocol_checks as checks
import sagaz.choreography._protocol_joins as joining

__all__ = ["Role"]


@dataclass(frozen=True, init=False, eq=False)
class Role:
    """What one participant of a choreography does. Its name is the participant's name.

    Parameters
    ----------
    handles:
        Each event type the participant handles, mapped to the event types its handler may
        emit. An empty set is a terminal handler: it publishes nothing, on purpose.
    emits:
        Event types the participant emits on its own initiative, outside any handler: the
        entry points of a transaction (``begin()``).
    compensates:
        Handled event types whose action has a compensation (``@compensate``).
    pivots:
        Handled event types whose handler is a pivot (``@on_event(pivot=True)``).
    joins:
        Sets of handled event types the participant joins (``@on_all``, #1034): its handler
        runs once all of a set arrived. They emit what the join's handler emits, and
        ``compensates=`` names a join by ``join_key(types)``.
    formerly:
        Names the participant had before a rename, as ``ChoreographedSaga(formerly=)``.
    description:
        Free text for people. It changes the digest, not an obligation.
    """

    handles: Mapping[str, frozenset[str]]
    emits: frozenset[str]
    compensates: frozenset[str]
    pivots: frozenset[str]
    joins: frozenset[frozenset[str]]
    formerly: frozenset[str]
    description: str

    def __init__(
        self,
        *,
        handles: Mapping[str, Iterable[str]] | None = None,
        emits: Iterable[str] = (),
        compensates: Iterable[str] = (),
        pivots: Iterable[str] = (),
        joins: Iterable[Iterable[str]] = (),
        formerly: Iterable[str] = (),
        description: str = "",
    ) -> None:
        handled = checks.handled_types({} if handles is None else handles)
        joined = joining.check_joins(joins, handled)
        undone = joining.compensations(compensates, joined)
        pivoted = checks.event_types("pivots", pivots)
        checks.within("compensates", undone - joining.keys(joined), handled)
        checks.within("pivots", pivoted, handled)
        entry = checks.event_types("emits", emits)
        if not handled and not entry:
            msg = "a role must handle or emit at least one event type (handles=, emits=)"
            raise checks.fail(msg)
        object.__setattr__(self, "handles", handled)
        object.__setattr__(self, "emits", entry)
        object.__setattr__(self, "compensates", undone)
        object.__setattr__(self, "pivots", pivoted)
        object.__setattr__(self, "joins", joined)
        object.__setattr__(self, "formerly", checks.participant_names("formerly", formerly))
        object.__setattr__(self, "description", checks.text_field(description))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Role):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __hash__(self) -> int:
        return hash(checks.encode(self.to_dict()))

    @property
    def emitted(self) -> frozenset[str]:
        """Every event type the role may emit: its entry points and its handlers' results."""
        return self.emits.union(*self.handles.values())

    @property
    def event_types(self) -> frozenset[str]:
        """Every event type the role handles or may emit."""
        return self.emitted.union(self.handles)

    def to_dict(self) -> dict[str, object]:
        """The role as plain data, every set as a sorted list."""
        return {
            "handles": {key: sorted(value) for key, value in self.handles.items()},
            "emits": sorted(self.emits),
            "compensates": sorted(self.compensates),
            "pivots": sorted(self.pivots),
            "formerly": sorted(self.formerly),
            "description": self.description,
            # Only when declared: a role without joins keeps the digest it had (#1034).
            **({"joins": joining.serialized(self.joins)} if self.joins else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Role:
        """The role :meth:`to_dict` wrote; an unknown key is refused."""
        checks.known_keys("role", checks.mapping("role", data), checks.ROLE_KEYS)
        handles = checks.mapping("handles", data.get("handles", {}))
        return cls(
            handles=cast("Mapping[str, Iterable[str]]", handles),  # checked by the constructor
            emits=checks.texts(data, "emits"),
            compensates=checks.texts(data, "compensates"),
            pivots=checks.texts(data, "pivots"),
            joins=checks.join_lists(data),
            formerly=checks.texts(data, "formerly"),
            description=checks.text_field(data.get("description", "")),
        )
