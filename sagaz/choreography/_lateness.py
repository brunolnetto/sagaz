"""Event-time deadlines, allowed lateness and late events (#749, docs/reference/time-axes.md).

A deadline is measured in processing time by default: on the owner's clock, from when
it recorded the transaction (#449). A participant whose ``deadline_policy`` is
``DeadlinePolicy(axis="event", allowed_lateness=...)`` measures it in event time instead:

- the deadline runs from the first event's ``created_at``;
- an event concluded before it (its own ``created_at``) is on time, even if it arrives
  later, as long as it arrives within the allowed lateness;
- the engine compensates once the deadline plus the allowed lateness passed on its clock
  and no completion concluded before the deadline arrived.

The owner judges each event of the transaction it receives (its handlers' and the
completion events): one concluded at or after the deadline, or arriving after the
allowed lateness, is not acted on (its handler does not run, a completion does not clear
the deadline) and the transaction is compensated with ``reason="late event"``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sagaz.choreography.events import COMPENSATE, Event
from sagaz.choreography.state._base import Deadline, ParticipantState
from sagaz.core import _checks
from sagaz.core.exceptions import SagaDefinitionError

logger = logging.getLogger("sagaz.choreography")

#: A deadline measured on the owner's clock, from when it recorded the transaction.
PROCESSING_TIME = "processing"
#: A deadline measured from the first event's ``created_at``, with an allowed lateness.
EVENT_TIME = "event"
#: ``reason`` of the compensation published when a late event arrives.
LATE_EVENT = "late event"


class Judge(Protocol):
    """What lateness reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    name: str
    _state: ParticipantState


def utcnow() -> datetime:
    """The engine's clock: what lateness is judged against (patched in tests)."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class DeadlinePolicy:
    """On which time axis a participant's ``begin(deadline=...)`` is measured (#749).

    *axis* is ``"processing"`` (the default, as before #749) or ``"event"``.
    *allowed_lateness* (seconds or a ``timedelta``, event time only) is how long after the
    deadline the engine still waits for events that concluded before it.
    """

    axis: str = PROCESSING_TIME
    allowed_lateness: timedelta | float = 0.0

    def __post_init__(self) -> None:
        _checks.one_of(
            "deadline axis", self.axis, (PROCESSING_TIME, EVENT_TIME), error=SagaDefinitionError
        )
        lateness = self.allowed_lateness
        seconds = lateness.total_seconds() if isinstance(lateness, timedelta) else lateness
        _checks.number("allowed_lateness", seconds, inclusive=True, error=SagaDefinitionError)
        if self.axis == PROCESSING_TIME and seconds:
            msg = "allowed_lateness applies to an event-time deadline: give axis='event'"
            raise SagaDefinitionError(msg)

    @classmethod
    def event_time(cls, allowed_lateness: timedelta | float = 0.0) -> DeadlinePolicy:
        """An event-time deadline policy with *allowed_lateness*."""
        return cls(EVENT_TIME, allowed_lateness)

    @property
    def lateness(self) -> timedelta:
        lateness = self.allowed_lateness
        return lateness if isinstance(lateness, timedelta) else timedelta(seconds=lateness)

    def due(self, first: Event, seconds: float) -> tuple[datetime, datetime | None]:
        """``(due_at, event_due_at)`` of a *seconds* deadline on a transaction begun by *first*.

        *due_at* is when the engine compensates, on its clock; *event_due_at*, for event
        time only, is the deadline events' ``created_at`` is judged against.
        """
        if self.axis == EVENT_TIME:
            event_due_at = first.created_at + timedelta(seconds=seconds)
            return event_due_at + self.lateness, event_due_at
        return utcnow() + timedelta(seconds=seconds), None


def supports_event_time(state: ParticipantState) -> bool:
    """True if *state* can keep event-time deadlines (it implements the #749 operations)."""
    kind = type(state)
    return (
        kind.deadline is not ParticipantState.deadline
        and kind.claim_deadline is not ParticipantState.claim_deadline
    )


@dataclass(frozen=True)
class Arrival:
    """One event's two times at the participant receiving it (time-axes.md).

    *event_time* is its ``created_at``, on the publisher's clock; *recorded_at* is when
    this participant recorded it, on its own. Their difference, the arrival delay,
    includes clock skew. ``sagaz_choreography_arrival_delay_seconds`` observes it (#750).
    """

    event_time: datetime
    recorded_at: datetime

    @property
    def delay(self) -> timedelta:
        return self.recorded_at - self.event_time


def arrival(event: Event) -> Arrival:
    """*event*'s :class:`Arrival` here, now."""
    return Arrival(event.created_at, utcnow())


@dataclass(frozen=True)
class Late:
    """An event the deadline's owner does not act on: it came too late (#749).

    *compensating* is True when this call claimed the deadline and asked for compensation;
    False when a claim already held it (the deadline expired, or another late event).
    """

    arrival: Arrival
    deadline: Deadline
    compensating: bool


async def judge(
    saga: Judge,
    event: Event,
    publish: Callable[[Event], Awaitable[None]],
    lease: timedelta,
    seen: Arrival | None = None,
) -> Late | None:
    """Judge *event* against *saga*'s event-time deadline for its transaction.

    ``None`` when it is on time, or the transaction has no event-time deadline of
    *saga*'s. Otherwise the event is late: unless a claim already holds the deadline,
    this claims it for *lease* and publishes ``choreography.compensate``. *seen* is the
    event's arrival here, when the caller already took it (the dispatcher, #750).
    """
    if not event.saga_id:
        return None
    deadline = await saga._state.deadline(saga.name, event.saga_id)
    if deadline is None or deadline.event_due_at is None:
        return None
    seen = seen or arrival(event)
    if seen.event_time < deadline.event_due_at and seen.recorded_at < deadline.due_at:
        return None  # concluded before the deadline, arrived within the allowed lateness
    claimed = await saga._state.claim_deadline(saga.name, event.saga_id, seen.recorded_at, lease)
    logger.warning(
        "%s does not act on late %r in %s: event time %s, recorded at %s;"
        " deadline %s (event time), allowed lateness until %s%s",
        saga.name,
        event.event_type,
        event.saga_id,
        seen.event_time.isoformat(),
        seen.recorded_at.isoformat(),
        deadline.event_due_at.isoformat(),
        deadline.due_at.isoformat(),
        "; compensating" if claimed else "",
    )
    if claimed:
        data = {
            "participant": saga.name,
            "reason": LATE_EVENT,
            "deadline": deadline.event_due_at.isoformat(),
            "deadline_axis": EVENT_TIME,
            "late_event_id": event.event_id,
            "late_event_type": event.event_type,
            "event_time": seen.event_time.isoformat(),
            "recorded_at": seen.recorded_at.isoformat(),
        }
        request = Event(COMPENSATE, data, source=saga.name).caused_by(event)
        await saga._state.publish(saga.name, request, publish)  # in dispatch's tenant scope
    return Late(seen, deadline, claimed)
