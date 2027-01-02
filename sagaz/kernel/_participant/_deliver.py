"""What a participant does with a delivered event (ADR-046 section 4, 3.x's ``Dispatcher``).

A delivery is decided in 3.x's order, with its arrival at ``now``:

1. a duplicate event id (handled, or at work): nothing;
2. a control event (``choreography.compensate``, ``.pivoted``, ``.stopped``, ``.resume``,
   ``.resolve``, ``.resumed``, ``.resolved``): acted on here, never refused nor late;
3. for a handled event, the transaction is compensated: refused (#446);
4. late for the transaction's event-time deadline (#749, #817): refused, and the owner
   asks for compensation with ``reason="late event"``, once;
5. for a handled event, the transaction completed: refused unless
   ``act_after_completion`` or it is a completion event (#816);
6. otherwise its handler runs (or it joins, #629).

Each delivery is then done for good; a completion event ends the transaction here,
unless it was late: it holds the actions for the owner's compensation (#817).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

from sagaz.kernel._participant import _handler, _joins, _recovery, _undo
from sagaz.kernel._participant._events import Delivered, Observe
from sagaz.kernel._participant._names import (
    AFTER_COMPENSATION,
    AFTER_COMPLETION,
    COMPENSATE,
    COMPENSATED,
    DUPLICATE,
    LATE,
    LATE_EVENT,
    PIVOTED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    STOPPED,
)
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import CarriedDeadline, Envelope


def on_delivered(tx: PTx, event: Delivered) -> None:
    envelope = event.envelope
    state = tx.state
    if not state.transaction_id:
        tx.set(transaction_id=envelope.saga_id, tenant_id=envelope.tenant_id)
    elif envelope.saga_id != state.transaction_id:
        return  # another transaction's: the shell keeps one state per transaction
    if envelope.event_id in state.handled or envelope.event_id in state.deliveries:
        tx.emit(Observe(envelope.event_id, envelope.event_type, DUPLICATE))
        return
    act = _ACTIONS.get(envelope.event_type)
    if act is not None:
        act(tx, envelope)
        tx.finish_delivery(envelope.event_id)
        return
    outcome = _business(tx, envelope)
    if outcome != _STARTED:
        _handler.close(tx, envelope, outcome)


#: A delivery whose handler now runs: it is closed when the handler ends.
_STARTED = "started"


def _business(tx: PTx, envelope: Envelope) -> str | None:
    """Refuse *envelope*, or start its handler; the outcome (``None``: neither)."""
    spec = tx.handler(envelope.event_type)
    joins = _joins.joins_of(tx, envelope.event_type)
    handles = spec is not None or bool(joins)
    if not handles and envelope.event_type not in tx.plan.completion_events:
        return None
    refused = _refusal(tx, envelope, handles)
    if refused is not None:
        return refused
    if joins:
        _joins.contribute(tx, envelope, joins)
        return None
    if spec is None:
        return None
    _handler.start(tx, envelope)
    return _STARTED


def _refusal(tx: PTx, envelope: Envelope, handles: bool) -> str | None:
    """Why *envelope* is not acted on, in 3.x's order; ``None`` if it is.

    The tombstones apply to the events the participant handles; a compensation report is
    neither refused nor late.
    """
    report = envelope.event_type == COMPENSATED
    ended = tx.state.ended if handles and not report else None
    if ended == "compensated":
        return AFTER_COMPENSATION
    if not report and _late(tx, envelope):
        return LATE
    if ended == "completed" and _refuses_after_completion(tx, envelope):
        return AFTER_COMPLETION
    return None


def _refuses_after_completion(tx: PTx, envelope: Envelope) -> bool:
    plan = tx.plan
    return not plan.act_after_completion and envelope.event_type not in plan.completion_events


def deadline_of(tx: PTx, envelope: Envelope) -> CarriedDeadline | None:
    """The event-time deadline *envelope* is judged against: carried, else the owner's."""
    carried = envelope.deadline
    if tx.plan.shared_deadlines and carried is not None:
        return carried if carried.axis == "event" else None
    owned = tx.state.deadline
    if owned is None or owned.event_due_at is None:
        return None
    return CarriedDeadline(tx.plan.participant, owned.event_due_at, owned.due_at)


def _late(tx: PTx, envelope: Envelope) -> bool:
    """True if *envelope* is late; its owner then asks for compensation, once (#749)."""
    deadline = deadline_of(tx, envelope)
    if deadline is None:
        return False
    if envelope.created_at < deadline.event_due_at and tx.now < deadline.due_at:
        return False
    if deadline.owner in tx.names() and claim_deadline(tx):
        data = {
            "participant": tx.plan.participant,
            "reason": LATE_EVENT,
            "deadline": deadline.event_due_at.isoformat(),
            "deadline_axis": "event",
            "late_event_id": envelope.event_id,
            "late_event_type": envelope.event_type,
            "event_time": envelope.created_at.isoformat(),
            "recorded_at": tx.now.isoformat(),
        }
        tx.publish(tx.envelope(COMPENSATE, data, envelope))
    return True


def claim_deadline(tx: PTx) -> bool:
    """Claim the owned deadline: False if there is none, or it is claimed or suspended."""
    owned = tx.state.deadline
    if owned is None or owned.claimed or owned.suspended_at is not None:
        return False
    tx.set(deadline=replace(owned, claimed=True))
    tx.put_log("claim_deadline", True)
    return True


# -- control events --------------------------------------------------------------------


def _compensate(tx: PTx, request: Envelope) -> None:
    _recovery.answer_compensated(tx, request)  # no stop is resumed from here on (#907)
    _undo.compensate(tx, request)


def _commit(tx: PTx, notice: Envelope) -> None:
    tx.record_action(notice)  # what it did so far stays done (#571)


def _suspend(tx: PTx, notice: Envelope) -> None:
    """A stop suspends the deadline this participant owns (#906)."""
    owned = tx.state.deadline
    if owned is None:
        return
    tx.record_action(notice)  # open until its answer arrives
    answered = {a.data.get("stop_id") for a in tx.state.actions if a.event_type == RESUMED}
    if notice.event_id in answered or owned.suspended_at is not None:
        return
    tx.set(deadline=replace(owned, suspended_at=tx.now))
    tx.put_log("suspend_deadline", tx.now.isoformat())


def _unsuspend(tx: PTx, fact: Envelope) -> None:
    """A resumed stop: the deadline resumes, later by the time it held, once none is open."""
    owned = tx.state.deadline
    if owned is None:
        return
    tx.record_action(fact)
    actions = tx.state.actions
    opened = {a.event_id for a in actions if a.event_type == STOPPED}
    answered = {a.data.get("stop_id") for a in actions if a.event_type == RESUMED}
    if opened - answered or owned.suspended_at is None:
        return
    held = max(tx.now - owned.suspended_at, timedelta(0))
    event_due = None if owned.event_due_at is None else owned.event_due_at + held
    later = replace(owned, due_at=owned.due_at + held, event_due_at=event_due, suspended_at=None)
    tx.set(deadline=later)
    tx.put_log("resume_deadline", tx.now.isoformat())
    tx.cancel_timer("deadline")
    tx.schedule("deadline", later.due_at)


def _end(tx: PTx, fact: Envelope) -> None:
    tx.finish(compensated=False)  # a person ended the transaction: as a completion (#816)


_ACTIONS: dict[str, Callable[[PTx, Envelope], None]] = {
    COMPENSATE: _compensate,
    PIVOTED: _commit,
    STOPPED: _suspend,
    RESUME: _recovery.resume,
    RESOLVE: _recovery.resolve,
    RESUMED: _unsuspend,
    RESOLVED: _end,
    "choreography.recovery_refused": lambda tx, envelope: None,
}
