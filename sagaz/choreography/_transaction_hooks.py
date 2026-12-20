"""The ``ChoreographyTracker``'s listener hooks: whole transactions, once each (#563).

A participant does not see the whole transaction, so ``on_saga_start``,
``on_saga_complete`` and ``on_saga_failed`` come from the tracker, the one observer of
every event, on the status transitions it records.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol

from sagaz.choreography._observe import Listeners, notify
from sagaz.choreography._status import (
    COMPLETED,
    FAILED,
    FORWARD_RECOVERY,
    PARTIALLY_COMMITTED,
    RECORD_NAME,
    ROLLED_BACK,
)
from sagaz.choreography._stops_fold import error, open_stops


class TransactionStatus(Protocol):
    """What the hooks read of a ``tracker.TransactionStatus`` (no import: no cycle)."""

    correlation_id: str
    tenant_id: str
    status: str
    participants: list[str]
    failure: dict[str, Any] | None
    stops: dict[str, dict[str, Any]]
    answers: dict[str, dict[str, Any]]

    def initiators(self) -> list[str]: ...


#: Transactions remembered as announced, so that a redelivered first event is not.
ANNOUNCED_LIMIT = 10_000


@dataclass(frozen=True)
class Change:
    """What observing one event did to its transaction."""

    started: bool  # the transaction was first recorded by this event
    before: str | None  # its status before (None if it was not known)
    status: TransactionStatus


#: One listener hook to call: its name and its arguments.
Call = tuple[str, tuple[object, ...]]


def plan(announced: OrderedDict[str, None], change: Change) -> list[Call]:
    """The hooks *change* calls for the whole transaction, in order (#740).

    *announced* holds the transactions whose start was already announced (bounded); it
    is updated here, so each transaction's start is planned once. The arguments are
    taken now: a queued call does not see the transaction change after it.
    """
    status = change.status
    key = status.correlation_id
    ctx: dict[str, Any] = {
        "saga_id": key,
        "tenant_id": status.tenant_id,
        "initiators": status.initiators(),
        "participants": list(status.participants),
        "status": status.status,
    }
    calls: list[Call] = []
    if change.started and key not in announced:
        announced[key] = None
        while len(announced) > ANNOUNCED_LIMIT:
            announced.popitem(last=False)
        calls.append(("on_saga_start", (RECORD_NAME, key, ctx)))
    if change.before == status.status:
        return calls
    if status.status == COMPLETED:
        calls.append(("on_saga_complete", (RECORD_NAME, key, ctx)))
    elif status.status in (ROLLED_BACK, PARTIALLY_COMMITTED, FAILED, FORWARD_RECOVERY):
        # A stop is announced as an orchestrated saga's is (#665): it needs a person.
        calls.append(("on_saga_failed", (RECORD_NAME, key, ctx, failure_error(status))))
    return calls


async def call(listeners: Listeners, calls: list[Call]) -> None:
    """Make *calls* on *listeners*, in order; each listener's error or timeout is its own."""
    for hook, args in calls:
        await notify(listeners, hook, *args)


async def announce(listeners: Listeners, announced: OrderedDict[str, None], change: Change) -> None:
    """Tell *listeners* what *change* means for the whole transaction, now (inline)."""
    await call(listeners, plan(announced, change))


def failure_error(status: TransactionStatus) -> Exception:
    """The error an ``on_saga_failed`` listener gets: the failing participant's report."""
    from sagaz.core.exceptions import SagaExecutionError

    if status.status == FORWARD_RECOVERY:
        stop = open_stops(status)[-1]
        stopped = f"{stop.get('participant')} stopped on {stop.get('failed_event_type')}"
        return SagaExecutionError(f"{stopped} for forward recovery: {error(stop)}")
    failure = status.failure or {}
    reason = failure.get("reason") or "the transaction was compensated"
    where = failure.get("participant")
    message = f"{where}: {reason}" if where else str(reason)
    if status.status == FAILED:
        message += " (and a compensation failed too)"
    return SagaExecutionError(message)
