"""Event-time deadlines, allowed lateness and late events (#749, docs/reference/time-axes.md).

A deadline is measured in processing time by default: on the owner's clock, from when
it recorded the transaction (#449). A transaction whose policy is
``DeadlinePolicy(axis="event", allowed_lateness=...)`` measures it in event time instead.
The policy is ``begin(deadline_policy=)``'s, else the participant's declared
``deadline_policy``, else its engine's ``deadline_policy`` (#818):

- the deadline runs from the first event's ``created_at``;
- an event concluded before it (its own ``created_at``) is on time, even if it arrives
  later, as long as it arrives within the allowed lateness;
- the engine compensates once the deadline plus the allowed lateness passed on its clock
  and no completion concluded before the deadline arrived.

Every participant judges each event of the transaction it receives (its handlers' and
the completion events): one concluded at or after the deadline, or arriving after the
allowed lateness, is not acted on (its handler does not run, a completion does not make
it forget its actions). The deadline travels with the transaction's events (#817,
``SharedDeadline``), so judging needs no store lookup. The owner then claims the deadline
in its state and, if no claim held it, compensates the transaction with
``reason="late event"``: once, across its replicas. An event without the deadline (from a
publisher before #817) is judged by the owner alone, from its state, as before.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

import sagaz.choreography._stamp as _stamp
import sagaz.core._checks as _checks
from sagaz.choreography._shared_deadline import EVENT_TIME, PROCESSING_TIME, SharedDeadline
from sagaz.choreography.events import COMPENSATE, Event
from sagaz.choreography.state._base import ParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.kernel import _lateness as _kernel

logger = logging.getLogger("sagaz.choreography")

#: ``reason`` of the compensation published when a late event arrives.
LATE_EVENT = "late event"


class Judge(Protocol):
    """What lateness reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    name: str
    formerly: tuple[str, ...]
    deadline_policy: DeadlinePolicy
    _state: ParticipantState
    _deadline_scope: PolicyScope
    _stamp: str | None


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
            return _kernel.event_due(first.created_at, seconds, self.lateness)
        return _kernel.processing_due(utcnow(), seconds), None  # the clock read stays here


#: ``ChoreographedSaga.deadline_policy`` when its class declares none (#818): told apart
#: by identity from a declared ``DeadlinePolicy()``, which it equals.
UNDECLARED = DeadlinePolicy()


@dataclass
class PolicyScope:
    """What decides a participant's deadline policy besides its class (#818).

    *engine* is its engine's ``deadline_policy``. *event_time_begun* is True once it
    began a transaction with an event-time deadline in this process.
    """

    engine: DeadlinePolicy | None = None
    event_time_begun: bool = field(default=False, compare=False)


def default_policy(saga: Judge) -> DeadlinePolicy:
    """*saga*'s policy for a ``begin()`` that gives none (#818).

    Its class's (or instance's) ``deadline_policy`` if declared, else its engine's, else
    processing time.
    """
    if saga.deadline_policy is not UNDECLARED:
        return saga.deadline_policy
    return saga._deadline_scope.engine or UNDECLARED


def may_own_event_time(saga: Judge) -> bool:
    """True if *saga* may own event-time deadlines: its state may hold one (#818).

    Its default policy is event time, or it began one (``begin(deadline_policy=)``)
    in this process. Only then does it look an event's deadline up in its state.
    """
    scope = saga._deadline_scope
    return scope.event_time_begun or getattr(default_policy(saga), "axis", None) == EVENT_TIME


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
    """An event a participant does not act on: it came too late (#749, #817).

    *owner* is True when the participant owns the deadline. *compensating* is True when
    this call claimed the deadline and asked for compensation; False when a claim already
    held it (the deadline expired, or another late event), or for any other participant:
    only the owner compensates.
    """

    arrival: Arrival
    deadline: SharedDeadline
    compensating: bool
    owner: bool = True


def owns(saga: Judge, deadline: SharedDeadline) -> bool:
    """True if *saga* owns *deadline*, under its name or one it had (#571)."""
    return deadline.owner == saga.name or deadline.owner in saga.formerly


async def deadline_of(saga: Judge, event: Event, *, shared: bool = True) -> SharedDeadline | None:
    """The event-time deadline *saga* judges *event* against, if any.

    The one *event* carries (#817), unless *shared* is False; otherwise, for a participant
    that may own one (:func:`may_own_event_time`, #818), the one in its state, as before
    #817: an event from a publisher that predates #817 does not carry it.
    """
    carried = event.deadline
    if shared and carried is not None:
        return carried if carried.axis == EVENT_TIME else None  # an axis added later
    if not event.saga_id or not may_own_event_time(saga):
        return None
    stored = await saga._state.deadline(saga.name, event.saga_id)
    if stored is None or stored.event_due_at is None:
        return None
    return SharedDeadline(saga.name, stored.event_due_at, stored.due_at)


async def judge(
    saga: Judge,
    event: Event,
    publish: Callable[[Event], Awaitable[None]],
    lease: timedelta,
    seen: Arrival | None = None,
    *,
    shared: bool = True,
) -> Late | None:
    """Judge *event* against its transaction's event-time deadline.

    ``None`` when it is on time, or the transaction has no event-time deadline *saga*
    knows of (:func:`deadline_of`). Otherwise the event is late. If *saga* owns the
    deadline, unless a claim already holds it in its state, this claims it for *lease*
    and publishes ``choreography.compensate``. *seen* is the event's arrival here, when
    the caller already took it (the dispatcher, #750).
    """
    if not event.saga_id:
        return None
    deadline = await deadline_of(saga, event, shared=shared)
    if deadline is None:
        return None
    seen = seen or arrival(event)
    if not deadline.late(seen.event_time, seen.recorded_at):
        return None  # concluded before the deadline, arrived within the allowed lateness
    owner = owns(saga, deadline)
    claimed = owner and await saga._state.claim_deadline(
        deadline.owner, event.saga_id, seen.recorded_at, lease
    )
    _log(saga, event, seen, deadline, "; compensating" if claimed else "")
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
        request = _stamp.stamped(saga._stamp, Event(COMPENSATE, data, source=saga.name))
        request = request.caused_by(event)
        await saga._state.publish(saga.name, request, publish)  # in dispatch's tenant scope
    return Late(seen, deadline, claimed, owner)


def _log(saga: Judge, event: Event, seen: Arrival, deadline: SharedDeadline, then: str) -> None:
    logger.warning(
        "%s does not act on late %r in %s: event time %s, recorded at %s;"
        " deadline %s (event time), allowed lateness until %s (owner %s)%s",
        saga.name,
        event.event_type,
        event.saga_id,
        seen.event_time.isoformat(),
        seen.recorded_at.isoformat(),
        deadline.event_due_at.isoformat(),
        deadline.due_at.isoformat(),
        deadline.owner,
        then,
    )
