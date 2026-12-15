"""A participant's stop for forward recovery, as its state keeps it (#665, ADR-045).

A handler that fails after a completed pivot, and whose recovery handler answers
``MANUAL_INTERVENTION`` (or an unusable answer), stops: its participant records a
:class:`Stop` and publishes the stop notice, ``choreography.stopped``. The stop waits
for a person, who answers it with a request (``choreography.resume`` or
``choreography.resolve``); a compensation answers it too. Exactly one answer wins a
stop (``ParticipantState.answer_stop``): the participant's state is the claim, so no
coordinator is needed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sagaz.choreography.events import Event

#: How a stop was answered: a person resumed it, or resolved its transaction, or the
#: transaction was compensated while it waited (ADR-045, section 5).
RESUME, RESOLVE, ANSWER_COMPENSATED = "resume", "resolve", "compensated"
ANSWERS = frozenset({RESUME, RESOLVE, ANSWER_COMPENSATED})


def _now() -> datetime:
    return datetime.now(UTC)


def check_answer(kind: str) -> str:
    """*kind*, if it is one of :data:`ANSWERS`."""
    if kind not in ANSWERS:
        msg = f"a stop is answered by one of {sorted(ANSWERS)}, not {kind!r}"
        raise ValueError(msg)
    return kind


@dataclass(frozen=True)
class Stop:
    """A handler of *participant* that stopped on *event*, waiting for a person.

    *stop_id* is the stop notice's ``event_id``. *reason* is the notice's ``reason``
    (``manual_intervention``, ``retries_exhausted``, ``handler_error``,
    ``invalid_answer`` or ``unsupported_answer``). *nested_saga_id* is the nested saga
    that stopped, for a participant whose handler runs one (#677).

    *answered_by* is the ``event_id`` of the request that won the stop, *answer* its kind
    (:data:`ANSWERS`) and *answered_at* when it won; all three are ``None`` while the stop
    is open. *tenant_id* is set by the state that stores it.
    """

    participant: str
    stop_id: str
    event: Event
    reason: str
    attempts: int = 1
    error_type: str = ""
    error_message: str = ""
    nested_saga_id: str | None = None
    stopped_at: datetime = field(default_factory=_now)
    tenant_id: str = "default"
    answered_by: str | None = None
    answer: str | None = None
    answered_at: datetime | None = None

    @property
    def correlation_id(self) -> str:
        """The transaction the stop belongs to: the failed event's ``saga_id``."""
        return self.event.saga_id or ""

    @property
    def failed_event_id(self) -> str:
        return self.event.event_id

    @property
    def open(self) -> bool:
        """True while no answer won the stop."""
        return self.answered_by is None

    def to_record(self) -> dict[str, Any]:
        """What the state stores of the stop, besides its key and its answer (JSON)."""
        return {
            "event": self.event.to_dict(),
            "reason": self.reason,
            "attempts": self.attempts,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "nested_saga_id": self.nested_saga_id,
            "stopped_at": self.stopped_at.isoformat(),
        }

    @classmethod
    def from_record(
        cls,
        participant: str,
        stop_id: str,
        record: dict[str, Any],
        tenant_id: str = "default",
        answer: tuple[str | None, str | None, datetime | None] = (None, None, None),
    ) -> Stop:
        """Inverse of :meth:`to_record`; *answer* is ``(answered_by, answer, answered_at)``."""
        answered_by, kind, answered_at = answer
        return cls(
            participant,
            stop_id,
            Event.from_dict(record["event"]),
            str(record["reason"]),
            int(record.get("attempts", 1)),
            str(record.get("error_type", "")),
            str(record.get("error_message", "")),
            record.get("nested_saga_id"),
            datetime.fromisoformat(str(record["stopped_at"])),
            tenant_id,
            answered_by,
            kind,
            answered_at,
        )
