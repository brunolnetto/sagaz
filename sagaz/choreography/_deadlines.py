"""Deadlines of choreographed transactions (#449).

The participant that starts a transaction with ``begin(..., deadline=...)``
owns its time limit. Its engine's :class:`DeadlineWatcher` claims expired
deadlines from the participant state and publishes ``choreography.compensate``
on the participant's behalf. A claim holds for ``lease`` seconds, so one replica
publishes. If that replica dies first, another publishes after the lease.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta

import sagaz.choreography._dispatch as _dispatch
import sagaz.choreography._stamp as _stamp
from sagaz.choreography._join_names import JOIN_INCOMPLETE
from sagaz.choreography._lateness import EVENT_TIME
from sagaz.choreography.events import COMPENSATE, Event
from sagaz.choreography.saga import ChoreographedSaga
from sagaz.choreography.state import ParticipantState
from sagaz.choreography.state._base import Deadline
from sagaz.core._poller import Poller
from sagaz.core.tenant import system_scope, tenant_scope

logger = logging.getLogger(__name__)


#: ``reason`` of the compensation published when a deadline expires.
DEADLINE_EXCEEDED = "deadline exceeded"


def compensation_request(deadline: Deadline, join: tuple[str, str] | None = None) -> Event:
    """The ``choreography.compensate`` an expired *deadline* publishes.

    For an event-time deadline (#749), ``deadline`` is the deadline in event time and
    ``allowed_lateness_until`` when the engine stopped waiting, on its clock. *join* is
    the ``(participant, join key)`` whose window it was (#629).
    """
    data = {"participant": deadline.participant, "reason": DEADLINE_EXCEEDED}
    if join is not None:
        data = {"participant": join[0], "reason": JOIN_INCOMPLETE, "join": join[1]}
    if deadline.event_due_at is None:
        data["deadline"] = deadline.due_at.isoformat()
    else:
        data["deadline"] = deadline.event_due_at.isoformat()
        data["deadline_axis"] = EVENT_TIME
        data["allowed_lateness_until"] = deadline.due_at.isoformat()
    return Event(
        COMPENSATE,
        data,
        saga_id=deadline.correlation_id,
        tenant_id=deadline.tenant_id,
        source=data["participant"],
    )


class DeadlineWatcher:
    """Publishes compensation for the expired deadlines of some participants."""

    def __init__(
        self,
        publish: Callable[[Event], Awaitable[None]],
        participants: Callable[[], Iterable[ChoreographedSaga]],
        *,
        poll_interval: float = 1.0,
        lease: float = 60.0,
    ) -> None:
        self._publish = publish
        self._participants = participants
        self.poll_interval = poll_interval
        self.lease = timedelta(seconds=lease)
        self._poller = Poller(self._check, poll_interval, name="choreography-deadlines")

    @property
    def running(self) -> bool:
        return self._poller.running

    def start(self) -> None:
        """Start polling (idempotent; needs a running event loop)."""
        self._poller.start()

    async def stop(self) -> None:
        """Stop after the check in progress, never in the middle of a database call."""
        await self._poller.stop()

    async def _check(self) -> None:
        try:
            await self.expire()
        except Exception:
            logger.exception("Checking choreography deadlines failed")

    async def expire(self, now: datetime | None = None) -> int:
        """Compensate the transactions whose deadline passed; return how many."""
        now = now or datetime.now(UTC)
        expired = 0
        stamps = {p.name: p._stamp for p in self._participants()}  # their blueprint (#758)
        joins = self._joins()
        for state, names in self._by_state().items():
            with system_scope():  # deadlines of every tenant
                due = await state.claim_due_deadlines(names, now, self.lease)
            for deadline in due:
                join = joins.get(deadline.participant)
                owner = deadline.participant if join is None else join[0]
                event = _stamp.stamped(stamps.get(owner), compensation_request(deadline, join))
                logger.warning(
                    "Transaction %s exceeded its deadline (%s); compensating",
                    deadline.correlation_id,
                    deadline.participant,
                )
                with tenant_scope(deadline.tenant_id):
                    # Through the owner's state: on the unified saga log the
                    # compensation request is logged and published atomically.
                    await state.publish(deadline.participant, event, self._publish)
                if _dispatch.CHOREOGRAPHY_DEADLINES is not None:
                    _dispatch.CHOREOGRAPHY_DEADLINES.labels(deadline.participant).inc()
                expired += 1
        return expired

    def _by_state(self) -> dict[ParticipantState, set[str]]:
        groups: dict[ParticipantState, set[str]] = {}
        for participant in self._participants():
            names = groups.setdefault(participant._state, set())
            names.add(participant.name)
            names.update(participant._joins.records(participant.name))  # windows (#629)
        return groups

    def _joins(self) -> dict[str, tuple[str, str]]:
        """Each join record's ``(participant, join key)``."""
        return {
            record: (participant.name, join.key)
            for participant in self._participants()
            for record, join in participant._joins.records(participant.name).items()
        }
