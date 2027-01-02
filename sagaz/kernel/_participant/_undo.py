"""A participant undoes its part of a transaction (#446, #561, #571, #676).

On ``choreography.compensate`` the participant ends its part (the ``compensated``
tombstone) and takes its recorded actions: those a pivot notice names in its lineage,
and its own pivots, are kept; the others are undone one at a time, newest first, each
with its compensation's attempts, under a ``compensation-timeout:<event_id>:<attempt>``
timer, waiting on ``compensation-retry:<event_id>:<attempt>`` between them. A
compensation that still fails is reported failed and the next one runs. Then the
participant publishes ``choreography.compensated`` with what it undid, failed and kept.

A handler that completes after the compensation is undone at once, and reported in a
second ``choreography.compensated`` marked ``late``: a late undo waits for the
compensation at work. A pivot completed late cannot be undone: it is reported kept.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

from sagaz.kernel._backoff import delay
from sagaz.kernel._commands import CancelCompensation, Notify, RunCompensation
from sagaz.kernel._events import CompensationFailed, CompensationSucceeded
from sagaz.kernel._participant._names import COMPENSATED, PIVOTED, RESUMED, STOPPED
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import Envelope, Hop, Undoing, UndoPlan

#: The notices a participant records as actions, and never undoes.
_NOTICES = frozenset({PIVOTED, STOPPED, RESUMED})


def split(tx: PTx, done: tuple[Envelope, ...]) -> tuple[list[Envelope], list[str]]:
    """*done* as (actions to undo, event types kept): what pivots committed stays done."""
    committed = {hop for notice in done if notice.event_type == PIVOTED for hop in notice.lineage}
    undo: list[Envelope] = []
    kept: list[str] = []
    for action in done:
        if action.event_type in _NOTICES:
            continue
        if _kept(tx, action, committed):
            kept.append(action.event_type)
        else:
            undo.append(action)
    return undo, kept


def _kept(tx: PTx, action: Envelope, committed: set[Hop]) -> bool:
    """A pivot's ancestor (its lineage names the action, #571), or a pivot of its own."""
    names = tx.names()
    if any(hop.event_id == action.event_id and hop.participant in names for hop in committed):
        return True
    spec = tx.handler(action.event_type)
    return spec is not None and spec.pivot


def compensate(tx: PTx, request: Envelope) -> None:
    """End this participant's part as compensated, and undo what it did, newest first."""
    done = tx.finish(compensated=True)
    undo, kept = split(tx, done)
    _queue(tx, Undoing(request, tuple(reversed(undo)), kept=tuple(kept)))


def undo_late(tx: PTx, action: Envelope) -> None:
    """Undo *action*, completed after the compensation; a pivot's is kept (#676)."""
    spec = tx.handler(action.event_type)
    if spec is not None and spec.pivot:
        _queue(tx, Undoing(action, (), kept=(action.event_type,), late=True))
    else:
        _queue(tx, Undoing(action, (action,), late=True))


def _queue(tx: PTx, job: Undoing) -> None:
    queue = tx.state.undoing
    tx.set(undoing=(*queue, job))
    if not queue:
        _next(tx)


def _plan(tx: PTx, action: Envelope) -> UndoPlan:
    spec = tx.handler(action.event_type)
    own = None if spec is None else spec.compensation
    return tx.plan.undo if own is None else own


def _next(tx: PTx) -> None:
    """Run the head job's next compensation; report the jobs that have none left."""
    while tx.state.undoing:
        head = tx.state.undoing[0]
        if head.todo:
            _run(tx, head)
            return
        _report(tx, head)
        tx.set(undoing=tx.state.undoing[1:])


def _run(tx: PTx, head: Undoing) -> None:
    action = head.todo[0]
    if not head.started:
        tx.emit(Notify("on_compensation_start", action.event_id))
        head = _replace_head(tx, started=True)
    tx.emit(RunCompensation(action.event_id, head.attempt))
    timeout = _plan(tx, action).timeout
    if timeout is not None:
        tx.schedule(f"compensation-timeout:{action.event_id}:{head.attempt}", tx.now + timeout)


def _replace_head(tx: PTx, **changes: Any) -> Undoing:
    head = replace(tx.state.undoing[0], **changes)
    tx.set(undoing=(head, *tx.state.undoing[1:]))
    return head


def _report(tx: PTx, head: Undoing) -> None:
    data: dict[str, object] = {
        "participant": tx.plan.participant,
        "undone": list(head.undone),
        "failed": list(head.failed),
        "kept": list(head.kept),
    }
    if head.late:
        data["late"] = True
    tx.publish(tx.envelope(COMPENSATED, data, head.cause))


def _at_work(tx: PTx, step: str, attempt: int) -> Undoing | None:
    """The head job, if *step*'s compensation attempt *attempt* is the one running."""
    if not tx.state.undoing:
        return None
    head = tx.state.undoing[0]
    if not head.todo or head.todo[0].event_id != step or head.attempt != attempt:
        return None
    return None if f"compensation-retry:{step}:{attempt}" in tx.state.timers else head


def _done(tx: PTx, head: Undoing, *, ok: bool) -> None:
    action = head.todo[0]
    kind = action.event_type
    tx.emit(Notify("on_compensation_complete" if ok else "on_compensation_failed", action.event_id))
    changes = {"undone": (*head.undone, kind)} if ok else {"failed": (*head.failed, kind)}
    _replace_head(tx, todo=head.todo[1:], attempt=0, started=False, **changes)
    _next(tx)


def on_compensated(tx: PTx, event: CompensationSucceeded) -> None:
    head = _at_work(tx, event.step, event.attempt)
    if head is None:
        return
    tx.cancel_timer(f"compensation-timeout:{event.step}:{event.attempt}")
    _done(tx, head, ok=True)


def on_compensation_failed(tx: PTx, event: CompensationFailed) -> None:
    head = _at_work(tx, event.step, event.attempt)
    if head is None:
        return
    tx.cancel_timer(f"compensation-timeout:{event.step}:{event.attempt}")
    _failed_attempt(tx, head)


def compensation_timed_out(tx: PTx, step: str, attempt: int) -> None:
    head = _at_work(tx, step, attempt)
    if head is None:
        return
    tx.emit(CancelCompensation(step, attempt))
    _failed_attempt(tx, head)


def _failed_attempt(tx: PTx, head: Undoing) -> None:
    action = head.todo[0]
    plan = _plan(tx, action)
    if head.attempt + 1 >= plan.attempts:
        _done(tx, head, ok=False)
        return
    seconds = delay(plan.base.total_seconds(), head.attempt, plan.max_delay.total_seconds())
    due = tx.now + timedelta(seconds=seconds)
    tx.schedule(f"compensation-retry:{action.event_id}:{head.attempt}", due)


def compensation_retry_due(tx: PTx, step: str, attempt: int) -> None:
    if not tx.state.undoing:
        return
    head = tx.state.undoing[0]
    if not head.todo or head.todo[0].event_id != step or head.attempt != attempt:
        return
    _run(tx, _replace_head(tx, attempt=attempt + 1))
