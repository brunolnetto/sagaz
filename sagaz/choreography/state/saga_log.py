"""Choreography participant state on the saga log (ADR-041 phase 3, #466).

A participant keeps, in the saga log's tables:

- a completed action is a ``saga_activity`` of the participant (its triggering
  event kept as the activity's ``result``, for compensation);
- the end of a participant's part of a transaction is its ``__transaction__``
  marker activity (``completed`` or ``compensated``: the tombstone of #446 and #816);
- handled deliveries are ``saga_delivery`` rows (reserved, with ``claimed_until``,
  while handled: #561), deadlines ``saga_deadline`` rows; :meth:`prune` deletes old
  finished deliveries, and keeps the rest of the log, which is the history (#696);
- a stop for forward recovery is a ``__stop__`` activity of the participant, and the
  request that won it a ``__stop_answer__`` activity, claimed insert-if-absent (#665).

And it makes publishing atomic: :meth:`publish` writes the published event to
the log, the triggering action it completes, the transaction (for the first
event) and an outbox message, in **one** database transaction. A
``ChoreographyRelay`` then delivers the outbox to the bus, so a crash can no
longer lose the state change or the event.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta

import sagaz.choreography.state._log_stops as _stops
from sagaz.choreography.events import Event
from sagaz.choreography.state._base import Deadline, ParticipantState
from sagaz.choreography.state._stop import Stop, check_answer
from sagaz.core.storage.saga_log import (
    TRANSACTION_MARKER,
    Activity,
    ConcurrencyError,
    Coordination,
    LogEvent,
    LogWrite,
    OutboxMessage,
    SagaLogStore,
    Transaction,
    choreography_kind,
)
from sagaz.core.storage.saga_log import Deadline as LogDeadline
from sagaz.core.tenant import tenant_scope

COMPLETED, COMPENSATED_STATUS = "completed", "compensated"
#: The delivery that lets a participant's part of a transaction end once; never pruned.
FINISH_CLAIM = "finish:"


def to_log_event(event: Event) -> LogEvent:
    """A choreography event as a saga log entry.

    Its ``recorded_at`` is not carried over: the log sets its own when it appends.
    """
    return LogEvent(
        transaction_id=event.saga_id or "",
        event_type=event.event_type,
        kind=choreography_kind(event.event_type),  # the pivot notice: PIVOT_NOTICE_KIND
        event_id=event.event_id,
        source=event.source,
        causation_id=event.causation_id,
        payload=dict(event.data),
        occurred_at=event.created_at,
        tenant_id=event.tenant_id,
    )


def from_log_event(entry: LogEvent) -> Event:
    """A saga log entry back as a choreography event."""
    return Event(
        entry.event_type,
        dict(entry.payload),
        saga_id=entry.transaction_id,
        event_id=entry.event_id,
        created_at=entry.occurred_at,
        tenant_id=entry.tenant_id,
        causation_id=entry.causation_id,
        source=entry.source,
        recorded_at=entry.recorded_at,
    )  # the log keeps the cause, not the lineage: the outbox message carries that


def _action(participant: str, event: Event) -> Activity:
    return Activity(
        event.saga_id or "",
        f"{participant}:{event.event_id}",
        participant,
        event.event_type,
        status=COMPLETED,
        triggered_by=event.event_id,
        result=event.to_dict(),
        started_at=event.created_at,
    )


def _published(event: Event, participant: str) -> LogWrite:
    """The write that logs *event* and queues it in the outbox, guarded by *participant*."""
    message = OutboxMessage(
        event.saga_id or "",
        event.event_type,
        event.to_dict(),
        log_event_id=event.event_id,
        partition_key=event.saga_id,
        aggregate_type="choreography",
    )
    return LogWrite(events=[to_log_event(event)], publish=[message], guard=participant)


def _deadline(d: LogDeadline) -> Deadline:
    return Deadline(
        d.tenant_id,
        d.owner,
        d.transaction_id,
        d.due_at,
        d.event_due_at,
        d.claimed_until,
        d.suspended_at,
    )


def _marker(participant: str, transaction_id: str, status: str) -> Activity:
    return Activity(
        transaction_id,
        f"{participant}:{TRANSACTION_MARKER}",
        participant,
        TRANSACTION_MARKER,
        status=status,
    )


class SagaLogParticipantState(ParticipantState):
    """Participant state, and atomic publishing, on a :class:`SagaLogStore`."""

    def __init__(self, log: SagaLogStore) -> None:
        self.log = log

    async def close(self) -> None:
        """Close the saga log: for a state built on a log of its own."""
        await self.log.close()

    async def record_action(self, participant: str, event: Event) -> bool:
        if not event.saga_id:
            return False
        action = _action(participant, event)
        batch = LogWrite(activities=[action], guard=participant)
        await self.log.write(batch)
        return await self._late(participant, event, action, batch.activities)

    async def _late(
        self, participant: str, cause: Event, action: Activity, written: list[Activity]
    ) -> bool:
        """True once if the write dropped *cause*'s action after a compensation (#676).

        The write's guard decides, in the write's database transaction, whether the
        participant's part had ended: a dropped action is no longer in *written* (the
        batch's activities, which the store filters). It was not recorded before
        either (an action recorded before the end stays in the log, and :meth:`finish`
        reads the actions after writing its marker, so the compensation undid it).
        The claim makes it once per action.
        """
        if any(a is action for a in written) or not cause.saga_id:
            return False
        if await self.ended(participant, cause.saga_id) != COMPENSATED_STATUS:
            return False
        recorded = any(
            a.activity_id == action.activity_id for a in await self.log.activities(cause.saga_id)
        )
        if recorded:
            return False
        return await self.log.claim_delivery(participant, f"undo:{cause.event_id}")

    async def finish(
        self, participant: str, correlation_id: str, *, compensated: bool
    ) -> list[Event]:
        status = COMPENSATED_STATUS if compensated else COMPLETED
        # Only the first finish of a participant's part returns its actions, so
        # two concurrent compensation requests never undo twice.
        first = await self.log.claim_delivery(participant, f"{FINISH_CLAIM}{correlation_id}")
        # The marker first: once it is written, no action is recorded (the write's
        # guard drops it), so the actions read after it are all there will be (#676).
        await self.log.write(
            LogWrite(
                activities=[_marker(participant, correlation_id, status)],
                clear_deadlines=[(correlation_id, participant)],
            )
        )
        return await self._actions(participant, correlation_id) if first else []

    async def actions(self, participant: str, correlation_id: str) -> list[Event]:
        return await self._actions(participant, correlation_id)

    async def _actions(self, participant: str, correlation_id: str) -> list[Event]:
        rows = [
            a
            for a in await self.log.activities(correlation_id)
            if a.participant == participant
            and a.name != TRANSACTION_MARKER
            and a.status == COMPLETED
            and isinstance(a.result, dict)
        ]
        rows.sort(key=lambda a: (a.started_at is None, a.started_at or datetime.min))
        return [Event.from_dict(a.result) for a in rows if a.result]

    async def was_compensated(self, participant: str, correlation_id: str) -> bool:
        return await self.ended(participant, correlation_id) == COMPENSATED_STATUS

    async def ended(self, participant: str, correlation_id: str) -> str | None:
        # The participant's marker: completed, or compensated (it never goes back).
        for a in await self.log.activities(correlation_id):
            if a.participant == participant and a.name == TRANSACTION_MARKER:
                return a.status if a.status in (COMPLETED, COMPENSATED_STATUS) else None
        return None

    async def first_delivery(self, participant: str, event_id: str) -> bool:
        return await self.log.claim_delivery(participant, event_id)

    async def claim_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        return await self.log.lease_delivery(participant, event_id, lease)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        await self.log.finish_delivery(participant, event_id)

    async def set_deadline(
        self,
        participant: str,
        correlation_id: str,
        due_at: datetime,
        event_due_at: datetime | None = None,
    ) -> None:
        deadline = LogDeadline(correlation_id, participant, due_at, event_due_at=event_due_at)
        await self.log.write(LogWrite(deadline=deadline, guard=participant))

    async def deadline(self, participant: str, correlation_id: str) -> Deadline | None:
        found = await self.log.deadline(participant, correlation_id)
        return None if found is None else _deadline(found)

    async def claim_deadline(
        self, participant: str, correlation_id: str, now: datetime, lease: timedelta
    ) -> bool:
        return await self.log.claim_deadline(participant, correlation_id, now, lease)

    async def claim_due_deadlines(
        self, participants: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        due = await self.log.claim_due_deadlines(participants, now, lease, limit)
        return [_deadline(d) for d in due]

    async def suspend_deadline(self, participant: str, correlation_id: str, at: datetime) -> bool:
        return await self.log.suspend_deadline(participant, correlation_id, at)

    async def resume_deadline(
        self, participant: str, correlation_id: str, at: datetime
    ) -> Deadline | None:
        found = await self.log.resume_deadline(participant, correlation_id, at)
        return None if found is None else _deadline(found)

    async def record_stop(self, stop: Stop) -> Stop:
        kept, activity = _stops.kept(await self.stops(stop.participant, stop.correlation_id), stop)
        if kept is not None:
            return kept
        return _stops.to_stop(await self.log.claim_activity(activity), None)

    async def publish_stop(
        self,
        stop: Stop,
        notice: Callable[[Stop], Event],
        send: Callable[[Event], Awaitable[None]],
    ) -> Stop:
        kept, activity = _stops.kept(await self.stops(stop.participant, stop.correlation_id), stop)
        if kept is not None:
            return kept  # its notice was written with it: the outbox delivers it
        batch = _published(notice(stop), stop.participant)
        batch.claims.append(activity)
        try:
            with tenant_scope(stop.event.tenant_id):
                await self.log.write(batch)
        except ConcurrencyError:  # a concurrent delivery recorded its own stop first
            return await self.record_stop(stop)
        return stop

    async def stops(self, participant: str, correlation_id: str) -> list[Stop]:
        return _stops.read(await self.log.activities(correlation_id), participant)

    async def answer_stop(
        self, participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
    ) -> bool:
        check_answer(kind)
        if not any(s.stop_id == stop_id for s in await self.stops(participant, correlation_id)):
            return False
        answer = _stops.answer_activity(participant, correlation_id, stop_id, request_id, kind)
        stored = await self.log.claim_activity(answer)
        return stored.triggered_by == request_id

    async def publish_answer(
        self,
        stop: Stop,
        request_id: str,
        kind: str,
        fact: Event,
        send: Callable[[Event], Awaitable[None]],
    ) -> bool:
        batch = _published(fact, stop.participant)
        batch.claims.append(
            _stops.answer_activity(
                stop.participant, stop.correlation_id, stop.stop_id, request_id, kind
            )
        )
        try:
            with tenant_scope(stop.tenant_id):
                await self.log.write(batch)
        except ConcurrencyError:  # answered: by this request, whose fact is logged, or another
            return await self.answer_stop(
                stop.participant, stop.correlation_id, stop.stop_id, request_id, kind
            )
        return True

    async def prune(self, older_than: timedelta, participant: str | None = None) -> int:
        """Delete the deliveries finished more than *older_than* ago, in the tenant (#696).

        Those of *participant*, or, with ``None``, of every participant that keeps
        deliveries in this log for the current tenant: participants, ``begin``'s
        correlation ids and a ``ConsumerInbox`` sharing the log. A redelivery of a
        deleted event is handled again. Never deleted: a reserved (in-flight) delivery,
        and the claim that ends a participant's part of a transaction once, since its
        actions stay in the log. Transactions, activities (stops included) and events
        are the log's history and are kept. Returns how many deliveries were deleted.
        """
        before = datetime.now(UTC) - older_than
        return await self.log.delete_deliveries(participant, before, keep_prefix=FINISH_CLAIM)

    def keeps_stops(self) -> bool:
        return super().keeps_stops() and self.log.keeps_stops()

    async def publish(
        self,
        participant: str,
        event: Event,
        send: Callable[[Event], Awaitable[None]],
        *,
        cause: Event | None = None,
        remember: bool = False,
        begin: bool = False,
    ) -> bool:
        if not event.saga_id:  # no transaction to record it in
            await send(event)
            return False
        batch = _published(event, participant)
        action = None
        if remember and cause is not None and cause.saga_id:
            action = _action(participant, cause)
            batch.activities.append(action)
        if begin:
            batch.transaction = Transaction(
                event.saga_id,
                event.event_type,
                Coordination.CHOREOGRAPHED,
                initiator=participant,
                started_at=event.created_at,
            )
        with tenant_scope(event.tenant_id):
            await self.log.write(batch)
            if action is None or cause is None:
                return False
            return await self._late(participant, cause, action, batch.activities)
