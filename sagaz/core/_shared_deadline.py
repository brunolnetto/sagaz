"""The deadline a transaction's events carry, so every participant judges lateness (#817).

The participant that begins a transaction with an event-time deadline (#749) owns it:
it keeps it in its participant state, the source of truth for claiming it. Its first
event also carries it, as :attr:`Event.deadline <sagaz.choreography.events.Event>`,
and ``caused_by`` copies it from cause to effect, as it does the trace context (#563).
So every participant of the transaction knows the deadline without a store lookup:

- *owner*: the participant that owns it (claims it, and publishes the compensation);
- *event_due_at*: the deadline, in event time, that events' ``created_at`` is judged
  against;
- *due_at*: the deadline plus the allowed lateness, on the owner's clock: an event
  recorded at or after it arrived too late.

Only event-time deadlines travel. A processing-time deadline is the owner's clock alone,
and nothing an event carries tells whether the owner's watcher fired before a completion
reached it (``docs/reference/time-axes.md``).

On the wire it is a dict of strings (``to_dict``): ``axis``, ``owner``, ``deadline`` and
``allowed_lateness_until``, the names ``choreography.compensate`` already uses. It is
left out of envelopes without one, so they are the same as before #817.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from sagaz.kernel import _lateness

#: A deadline measured on the owner's clock, from when it recorded the transaction.
PROCESSING_TIME = "processing"
#: A deadline measured from the first event's ``created_at``, with an allowed lateness.
EVENT_TIME = "event"


def _utc(value: object, key: str) -> datetime:
    if not isinstance(value, str):
        msg = f"the deadline's {key!r} must be an ISO 8601 string, not {value!r}"
        raise ValueError(msg)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class SharedDeadline:
    """A transaction's event-time deadline, as its events carry it (#817)."""

    owner: str
    event_due_at: datetime
    due_at: datetime
    axis: str = EVENT_TIME

    def late(self, event_time: datetime, recorded_at: datetime) -> bool:
        """True if an event concluded at *event_time* and recorded at *recorded_at* is late.

        Late when it concluded at or after the deadline (the same answer everywhere: both
        times travel with the events), or was recorded at or after the allowed lateness
        (on the clock of the participant that recorded it).
        """
        return _lateness.is_late(event_time, recorded_at, self.event_due_at, self.due_at)

    def to_dict(self) -> dict[str, str]:
        """The envelope's ``deadline`` field."""
        return {
            "axis": self.axis,
            "owner": self.owner,
            "deadline": self.event_due_at.isoformat(),
            "allowed_lateness_until": self.due_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> SharedDeadline:
        """Inverse of :meth:`to_dict`; keys added later are ignored."""
        owner = payload.get("owner")
        if not isinstance(owner, str) or not owner:
            msg = f"the deadline's 'owner' must be a participant name, not {owner!r}"
            raise ValueError(msg)
        return cls(
            owner,
            _utc(payload.get("deadline"), "deadline"),
            _utc(payload.get("allowed_lateness_until"), "allowed_lateness_until"),
            str(payload.get("axis") or EVENT_TIME),
        )


def carried(value: object) -> SharedDeadline | None:
    """The deadline an envelope's ``deadline`` field holds, if any (absent before #817)."""
    if not value:
        return None
    if not isinstance(value, Mapping):
        msg = f"an envelope's 'deadline' must be a mapping, not {value!r}"
        raise ValueError(msg)
    return SharedDeadline.from_dict(value)
