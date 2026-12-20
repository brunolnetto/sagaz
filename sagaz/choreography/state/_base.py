"""What a choreography participant must remember (#448).

To compensate correctly and handle each delivery once, a participant keeps,
per transaction (correlation id):

- the actions it completed that have a ``@compensate`` method;
- whether the transaction is finished (completed or compensated), so late
  actions are not remembered and later business events are not acted on: a
  tombstone, after a compensation (#446) or a completion (#816);
- which deliveries (``event_id``) it already handled, and which it is
  handling now (a reservation that expires if the handler dies, #561);
- which actions are settled: returned by the end of their transaction, or claimed
  for a late undo, so an action is never undone twice (#676);
- its stops for forward recovery, and who answered each (#665, ADR-045).

:class:`ParticipantState` stores this. The in-memory implementation is the
default; the SQL ones survive restarts and are shared by every replica of a
participant. All operations act in the current tenant scope (ADR-020).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sagaz.choreography.events import Event
from sagaz.choreography.state._stop import Stop
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage._error_metrics import InstrumentedStorage

COMPLETED, COMPENSATED = "completed", "compensated"


@dataclass(frozen=True)
class Deadline:
    """A transaction that *participant* wants completed by *due_at* (#449).

    *due_at* is when the engine compensates, on its clock. *event_due_at* is set for an
    event-time deadline (#749): the deadline events' ``created_at`` is judged against,
    *due_at* being that plus the allowed lateness. ``None`` (every deadline stored before
    #749) is a processing-time deadline. *claimed_until* is the current claim, if any.
    *suspended_at* is set while a stop for forward recovery holds it (#665).
    """

    tenant_id: str
    participant: str
    correlation_id: str
    due_at: datetime
    event_due_at: datetime | None = None
    claimed_until: datetime | None = None
    suspended_at: datetime | None = None


def resumed(deadline: Deadline, at: datetime) -> Deadline:
    """*deadline*, suspended, resumed at *at* with the budget it had left (#665).

    Its due times move later by how long it was suspended, never earlier.
    """
    if deadline.suspended_at is None:
        return deadline
    held = max(at - deadline.suspended_at, timedelta(0))
    event_due = None if deadline.event_due_at is None else deadline.event_due_at + held
    return replace(
        deadline, due_at=deadline.due_at + held, event_due_at=event_due, suspended_at=None
    )


#: What a state implements to keep stops for forward recovery (#665).
RECOVERY_OPERATIONS = (
    "actions",
    "record_stop",
    "stops",
    "answer_stop",
    "suspend_deadline",
    "resume_deadline",
)


class ParticipantState(InstrumentedStorage, ABC, store="saga"):
    """Per-participant, per-transaction memory of a choreography participant."""

    @abstractmethod
    async def record_action(self, participant: str, event: Event) -> bool:
        """Remember that *participant* completed the action triggered by *event*.

        Ignored when the event's transaction is already finished, and for an
        event already recorded.

        Returns True when the caller must undo the action now (#676): its handler was
        still running when *participant* compensated the transaction, so the
        compensation could not find it. The check and the claim are one atomic step,
        and True is returned once per action: never for one the end of the transaction
        returned (:meth:`finish`), nor twice for one action. A state that returns
        ``None`` (before #676) never undoes such an action.
        """

    @abstractmethod
    async def finish(
        self, participant: str, correlation_id: str, *, compensated: bool
    ) -> list[Event]:
        """End *participant*'s part of *correlation_id*.

        Returns the recorded actions, oldest first, and forgets them, together
        with its deadline. Once compensated, a transaction stays compensated.
        """

    async def actions(self, participant: str, correlation_id: str) -> list[Event]:
        """*participant*'s recorded actions of *correlation_id*, oldest first, kept (#665).

        What :meth:`finish` would return, without ending anything: a forward recovery
        handler is asked only after a pivot notice recorded here. This default has none,
        so a state without it refuses recovery handlers (:func:`require_recovery`).
        """
        return []

    @abstractmethod
    async def was_compensated(self, participant: str, correlation_id: str) -> bool:
        """True if *participant* compensated *correlation_id*."""

    async def ended(self, participant: str, correlation_id: str) -> str | None:
        """How *participant*'s part of *correlation_id* ended (#816).

        ``COMPENSATED``, ``COMPLETED``, or ``None`` while it has not ended (or was
        forgotten: pruned, or evicted from a bounded store).

        This default knows compensations only (:meth:`was_compensated`): with a state
        that does not implement it, participants keep acting on business events that
        arrive after a completion, as before #816.
        """
        return COMPENSATED if await self.was_compensated(participant, correlation_id) else None

    @abstractmethod
    async def first_delivery(self, participant: str, event_id: str) -> bool:
        """Claim *event_id* for *participant*: True the first time only."""

    async def claim_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        """Reserve *event_id* for *participant* while its handler runs (#561).

        True if the caller may handle the delivery now: it was never seen, or
        an earlier reservation expired (its handler died). The reservation
        holds for *lease*; :meth:`finish_delivery` makes it final. A delivery
        reserved and not expired, or finished, returns False.

        This default never expires a reservation (at most once): a state that
        does not implement leases keeps the behaviour of :meth:`first_delivery`.
        """
        return await self.first_delivery(participant, event_id)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        """Mark *event_id* handled by *participant* for good: it is never claimed again."""

    @abstractmethod
    async def set_deadline(
        self,
        participant: str,
        correlation_id: str,
        due_at: datetime,
        event_due_at: datetime | None = None,
    ) -> None:
        """Expect *correlation_id* to finish by *due_at* (ignored if it already ended).

        *event_due_at* makes it an event-time deadline (#749, see :class:`Deadline`).
        """

    async def deadline(self, participant: str, correlation_id: str) -> Deadline | None:
        """*participant*'s deadline for *correlation_id*, if it has one (#749).

        This default has none: a state without it supports processing-time deadlines only,
        and ``begin()`` refuses an event-time deadline on it.
        """
        return None

    async def claim_deadline(
        self, participant: str, correlation_id: str, now: datetime, lease: timedelta
    ) -> bool:
        """Claim *participant*'s deadline for *correlation_id* for *lease* (#749).

        True if it exists and no claim holds it at *now*: the caller then publishes the
        compensation, as :meth:`claim_due_deadlines` claimers do.
        """
        return False

    @abstractmethod
    async def claim_due_deadlines(
        self, participants: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        """Claim deadlines of *participants* due at *now*, in every tenant.

        A claimed deadline is not returned again for *lease*, so one replica
        acts on it. It is deleted when its transaction finishes; if the claimer
        dies first, the lease expires and another replica claims it. A suspended
        deadline (:meth:`suspend_deadline`) is not claimed.
        """

    async def suspend_deadline(self, participant: str, correlation_id: str, at: datetime) -> bool:
        """Suspend *participant*'s deadline for *correlation_id* at *at* (#665).

        While suspended, it is not claimed (:meth:`claim_due_deadlines`,
        :meth:`claim_deadline`). True if this call suspended it; False if there is none,
        or it was suspended already: the first suspension's time is kept, so a second
        stop of the transaction does not shorten the budget.

        This default suspends nothing: a deadline kept by a state without it keeps
        running while a stop waits.
        """
        return False

    async def resume_deadline(
        self, participant: str, correlation_id: str, at: datetime
    ) -> Deadline | None:
        """Resume a suspended deadline at *at*, with the budget it had left (#665).

        Its due times move later by how long it was suspended (``at - suspended_at``,
        never negative). Returns the deadline as resumed, or None if there is none or it
        was not suspended.
        """
        return None

    async def record_stop(self, stop: Stop) -> Stop:
        """Remember *stop*, open, in the current tenant; return the stop that is kept (#665).

        Idempotent: while a stop of *stop.participant* for the same failed event is
        open, that one is returned and *stop* is not recorded (a redelivery of the
        failed event publishes the notice again under the same ``stop_id``). A stop
        whose ``stop_id`` is recorded already is returned as stored. Once the open stop
        is answered, the same event can stop again, under a new ``stop_id``.

        This default refuses: a state without stops refuses recovery handlers
        (:func:`require_recovery`).
        """
        msg = f"{type(self).__name__} does not keep stops for forward recovery"
        raise NotImplementedError(msg)

    async def publish_stop(
        self,
        stop: Stop,
        notice: Callable[[Stop], Event],
        send: Callable[[Event], Awaitable[None]],
    ) -> Stop:
        """Record *stop* and publish its *notice*; return the stop that is kept (#906).

        Called again for a redelivery of the failed event. Here the two steps are separate
        (:meth:`record_stop`, then ``send``), so a redelivery publishes the notice of the
        kept stop again, under the same ``stop_id``; the unified saga log writes both in
        one database transaction, so the notice of a recorded stop is in its outbox.
        """
        kept = await self.record_stop(stop)
        await self.publish(stop.participant, notice(kept), send)
        return kept

    async def stops(self, participant: str, correlation_id: str) -> list[Stop]:
        """*participant*'s stops of *correlation_id*, open or answered, oldest first (#665).

        Kept until answered, whatever ends the transaction: :meth:`finish` and
        :meth:`prune` leave an open stop alone. This default has none.
        """
        return []

    async def answer_stop(
        self, participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
    ) -> bool:
        """Answer *participant*'s stop *stop_id* of *correlation_id* with *request_id* (#665).

        One atomic compare-and-set on the stop's answer: True when the stop was open
        (the request wins it) or is already answered by *request_id* (its redelivery wins
        again); False when another request won it, or there is no such stop. *kind* is
        one of ``resume``, ``resolve`` or ``compensated`` (a ``ValueError`` otherwise);
        a redelivery keeps the kind that won. This default has no stops.
        """
        return False

    async def publish_answer(
        self,
        stop: Stop,
        request_id: str,
        kind: str,
        fact: Event,
        send: Callable[[Event], Awaitable[None]],
    ) -> bool:
        """:meth:`answer_stop` with *request_id*, and publish *fact* if it won (#907).

        Here the two steps are separate, so a redelivery of the winning request publishes
        the fact again; the unified saga log writes both in one database transaction.
        """
        won = await self.answer_stop(
            stop.participant, stop.correlation_id, stop.stop_id, request_id, kind
        )
        if won:
            await self.publish(stop.participant, fact, send)
        return won

    def keeps_stops(self) -> bool:
        """True if this state implements every operation of :data:`RECOVERY_OPERATIONS`."""
        kind = type(self)
        return all(
            getattr(kind, name) is not getattr(ParticipantState, name)
            for name in RECOVERY_OPERATIONS
        )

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
        """Publish *event* for *participant*, first recording *cause* if *remember*.

        *begin* marks the first event of a transaction. Here the two steps are
        separate (record, then ``send`` on the bus); the unified saga log does
        both in one database transaction through its outbox (ADR-041). Returns
        what :meth:`record_action` returned for *cause* (False if not recorded).
        """
        late = False
        if remember and cause is not None:
            late = bool(await self.record_action(participant, cause))
        await send(event)
        return late

    async def prune(self, older_than: timedelta) -> int:
        """Delete finished transactions and handled deliveries older than *older_than*.

        Stops answered before then go too; an open stop is kept, however old (#665).
        Returns how many records were deleted. Bounded stores prune themselves.
        """
        return 0

    async def close(self) -> None:
        """Release connections."""


def require_recovery(state: ParticipantState, participant: str) -> None:
    """Refuse a recovery handler for *participant* unless *state* keeps stops (#665).

    Called when a recovery handler is registered, as ``begin()`` refuses an event-time
    deadline on a state that does not keep one. Raises ``SagaDefinitionError``.
    """
    if not state.keeps_stops():
        msg = (
            f"{participant} has a forward recovery handler, but {type(state).__name__} "
            "does not keep stops (actions, record_stop, stops, answer_stop, "
            "suspend_deadline, resume_deadline): give the engine a state that does"
        )
        raise SagaDefinitionError(msg)
