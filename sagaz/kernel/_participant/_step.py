"""``participant_step(plan, state, event, now)``: the choreography participant's kernel.

ADR-046 section 4. Each call is one transition of one participant in one transaction. It
returns the new state and the commands, led by exactly one ``WriteLog``; once the
transaction is known, its write starts with the transition's ``KernelStep`` journal row
(#1119), so the state is a fold of the log. An input the state does not expect (a stale
outcome, a cancelled timer) is journaled and changes nothing else but ``last_now``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from sagaz.kernel._canonical import utc
from sagaz.kernel._commands import AskRecovery, Command, RunCompensation
from sagaz.kernel._events import (
    CompensationFailed,
    CompensationSucceeded,
    KernelEvent,
    Recovered,
    RecoveryDecided,
    TimerFired,
)
from sagaz.kernel._journal import record_input
from sagaz.kernel._lateness import event_due
from sagaz.kernel._participant import _deliver, _handler, _joins, _recovery, _undo
from sagaz.kernel._participant._events import (
    Begin,
    Delivered,
    Emitted,
    HandlerFailed,
    HandlerSucceeded,
    RunHandler,
)
from sagaz.kernel._participant._names import COMPENSATE, DEADLINE_EXCEEDED
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import (
    CarriedDeadline,
    OwnedDeadline,
    ParticipantPlan,
    Participation,
)

#: What ``participant_step()`` returns: the new state and the commands, in emission order.
ParticipantTransition = tuple[Participation, tuple[Command, ...]]


def participant_step(
    plan: ParticipantPlan, state: Participation, event: KernelEvent, now: datetime
) -> ParticipantTransition:
    """The transition of *state* on *event* at *now*, under *plan*."""
    instant = utc(now)
    if instant < state.last_now:
        msg = f"now {instant.isoformat()} is before the last one, {state.last_now.isoformat()}"
        raise ValueError(msg)
    tx = PTx(plan, state, instant)
    handler = _HANDLERS.get(type(event))
    if handler is not None:
        handler(tx, event)
    record_input(tx, event)
    return tx.result()


def _begin(tx: PTx, event: Begin) -> None:
    """The first event of a transaction this participant begins, with its deadline."""
    if tx.state.transaction_id:
        return
    tx.set(transaction_id=event.transaction_id, tenant_id=event.tenant_id)
    first = tx.envelope(event.event_type, dict(event.data), None)
    if event.deadline is not None:
        if event.axis == "event":
            due_at, event_due_at = event_due(
                tx.now, event.deadline.total_seconds(), event.allowed_lateness
            )
            carried = CarriedDeadline(tx.plan.participant, event_due_at, due_at)
            first = replace(first, deadline=carried)
            owned = OwnedDeadline(due_at, event_due_at)
        else:
            owned = OwnedDeadline(tx.now + event.deadline)
        tx.set(deadline=owned)
        tx.put_log("deadline", _deadline_row(owned))
        tx.schedule("deadline", owned.due_at)
    tx.publish(first, begin=True)


def _deadline_row(owned: OwnedDeadline) -> dict[str, str | None]:
    event_due = None if owned.event_due_at is None else owned.event_due_at.isoformat()
    return {"due_at": owned.due_at.isoformat(), "event_due_at": event_due}


def _timer(tx: PTx, event: TimerFired) -> None:
    key = event.key
    due_at = tx.state.timers.get(key)
    if due_at is None:  # cancelled, or already fired: nothing to do
        return
    tx.fired(key)
    kind, _, rest = key.partition(":")
    if kind == "deadline":
        _deadline_over(tx)
    elif kind == "hold":
        if tx.state.held and tx.state.ended is None:
            tx.finish(compensated=False)  # the owner judged the completion on time (#817)
    elif kind == "window":
        _joins.window_over(tx, rest, due_at)
    else:
        event_id, _, attempt = rest.rpartition(":")
        _EVENT_TIMERS[kind](tx, event_id, int(attempt))


def _deadline_over(tx: PTx) -> None:
    """The owned deadline passed: ask for compensation, unless claimed or suspended."""
    owned = tx.state.deadline
    if owned is None or not _deliver.claim_deadline(tx):
        return
    data = {"participant": tx.plan.participant, "reason": DEADLINE_EXCEEDED}
    fields = _joins.deadline_fields(owned.due_at, owned.event_due_at)
    tx.publish(tx.envelope(COMPENSATE, {**data, **fields}, None))


_EVENT_TIMERS: dict[str, Callable[[PTx, str, int], None]] = {
    "timeout": _handler.timed_out,
    "retry": _handler.retry_due,
    "compensation-timeout": _undo.compensation_timed_out,
    "compensation-retry": _undo.compensation_retry_due,
}


def _recovered(tx: PTx, event: Recovered) -> None:
    """The shell restarted: run again what was at work, and schedule the timers again."""
    deliveries = tx.state.deliveries
    for event_id in sorted(deliveries):
        delivery = deliveries[event_id]
        if delivery.status == "running":
            tx.emit(RunHandler(event_id, delivery.attempt))
        elif delivery.status == "asking" and delivery.failure is not None:
            tx.emit(AskRecovery(event_id, delivery.failure))
    if tx.state.undoing:
        head = tx.state.undoing[0]
        if head.started and head.todo:
            action = head.todo[0].event_id
            if f"compensation-retry:{action}:{head.attempt}" not in tx.state.timers:
                tx.emit(RunCompensation(action, head.attempt))
    timers = tx.state.timers
    for key in sorted(timers, key=lambda k: (timers[k], k)):
        tx.schedule(key, timers[key])


#: The handler of each input type; each takes the event of its own type.
_HANDLERS: dict[type[KernelEvent], Callable[[PTx, Any], None]] = {
    Begin: _begin,
    Delivered: _deliver.on_delivered,
    Emitted: _handler.on_emitted,
    HandlerSucceeded: _handler.on_succeeded,
    HandlerFailed: _handler.on_failed,
    CompensationSucceeded: _undo.on_compensated,
    CompensationFailed: _undo.on_compensation_failed,
    RecoveryDecided: _recovery.on_decided,
    TimerFired: _timer,
    Recovered: _recovered,
}
