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
  for a late undo, so an action is never undone twice (#676).

:class:`ParticipantState` stores this. The in-memory implementation is the
default; the SQL ones survive restarts and are shared by every replica of a
participant. All operations act in the current tenant scope (ADR-020).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

from sagaz.choreography.events import Event
from sagaz.core.storage._error_metrics import InstrumentedStorage

COMPLETED, COMPENSATED = "completed", "compensated"


@dataclass(frozen=True)
class Deadline:
    """A transaction that *participant* wants completed by *due_at* (#449).

    *due_at* is when the engine compensates, on its clock. *event_due_at* is set for an
    event-time deadline (#749): the deadline events' ``created_at`` is judged against,
    *due_at* being that plus the allowed lateness. ``None`` (every deadline stored before
    #749) is a processing-time deadline. *claimed_until* is the current claim, if any.
    """

    tenant_id: str
    participant: str
    correlation_id: str
    due_at: datetime
    event_due_at: datetime | None = None
    claimed_until: datetime | None = None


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
        dies first, the lease expires and another replica claims it.
        """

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

        Returns how many records were deleted. Bounded stores prune themselves.
        """
        return 0

    async def close(self) -> None:
        """Release connections."""
