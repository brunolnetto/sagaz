"""The compensation of an orchestrated saga, level by level (ADR-046 section 3, #1118).

Compensation levels are the reverse of the covered steps' dependencies, each in
declaration order (#1113). A level's compensations start together; the next level opens
once each of them compensated or failed for good. Tainted steps and reached pivots are
left done (ADR-023), unless forward recovery chose ``COMPENSATE_PIVOT``. Each attempt
runs under a ``compensation-timeout:<step>:<attempt>`` timer and a failed attempt waits
on ``compensation-retry:<step>:<attempt>``, with the compensation's own backoff (#970).
"""

from __future__ import annotations

from datetime import timedelta

from sagaz.kernel._backoff import delay
from sagaz.kernel._commands import CancelCompensation, Notify, RunCompensation
from sagaz.kernel._events import CompensationFailed, CompensationSucceeded
from sagaz.kernel._graph import compensable, compensation_order
from sagaz.kernel._hooks import call_hook
from sagaz.kernel._outcome import finish
from sagaz.kernel._tx import Tx
from sagaz.kernel._values import CompensationPlan, StepState

_AT_WORK = frozenset({"compensating", "compensation_waiting"})
_OVER = frozenset({"compensated", "compensation_failed"})


def begin_compensation(tx: Tx) -> None:
    """``CompensationStarted``, then the first compensation level."""
    failure = tx.state.failure
    payload = {
        "failed_step": "" if failure is None else failure.step,
        "error_type": "" if failure is None else failure.error_type,
        "error_message": "" if failure is None else failure.message,
        "ordered_by": "",
        "note": "",
    }
    tx.event("CompensationStarted", payload)
    tx.change_status("compensating")
    advance(tx)


def advance(tx: Tx) -> None:
    """Start the next level's compensations, or end the saga when none is left."""
    for level in compensation_order(tx.plan, tx.state):
        todo = [name for name in level if compensable(tx.plan, tx.state, name)]
        if any(_status(tx, name) in _AT_WORK for name in todo):
            return
        pending = [name for name in todo if _status(tx, name) not in _OVER]
        if pending:
            for name in pending:
                tx.emit(Notify("on_compensation_start", name))
                call_hook(tx, "on_compensate", name)
                _run(tx, name, 0)
            return
    finish(tx)


def _status(tx: Tx, name: str) -> str:
    current = tx.get(name)
    assert current is not None
    return current.status


def _plan(tx: Tx, name: str) -> CompensationPlan:
    plan = tx.spec(name).compensation
    assert plan is not None  # only a step with a compensation is in the levels
    return plan


def _run(tx: Tx, name: str, attempt: int) -> None:
    tx.update(name, status="compensating", compensation_attempt=attempt)
    tx.emit(RunCompensation(name, attempt))
    key = f"compensation-timeout:{name}:{attempt}"
    tx.schedule(key, tx.now + _plan(tx, name).timeout)


def _running(tx: Tx, name: str, attempt: int) -> StepState | None:
    current = tx.get(name) if tx.known(name) else None
    if tx.state.status != "compensating" or current is None:
        return None
    if current.status != "compensating" or current.compensation_attempt != attempt:
        return None
    return current


def on_compensated(tx: Tx, event: CompensationSucceeded) -> None:
    if _running(tx, event.step, event.attempt) is None:
        return
    name = event.step
    tx.cancel_timer(f"compensation-timeout:{name}:{event.attempt}")
    tx.update(name, status="compensated")
    tx.event("StepCompensated", {"step_name": name}, name)
    tx.activity(name, "compensated")
    tx.emit(Notify("on_compensation_complete", name))
    advance(tx)


def on_compensation_failed(tx: Tx, event: CompensationFailed) -> None:
    if _running(tx, event.step, event.attempt) is None:
        return
    name, attempt = event.step, event.attempt
    tx.cancel_timer(f"compensation-timeout:{name}:{attempt}")
    plan = _plan(tx, name)
    if attempt < plan.max_retries:
        tx.update(name, status="compensation_waiting")
        seconds = delay(plan.base.total_seconds(), attempt, plan.max_delay.total_seconds())
        due = tx.now + timedelta(seconds=seconds)
        tx.schedule(f"compensation-retry:{name}:{attempt + 1}", due)
        return
    message = event.message or event.error_type
    tx.update(name, status="compensation_failed")
    tx.set(compensation_failed=True)
    payload = {"step_name": name, "error_type": event.error_type, "error_message": message}
    tx.event("StepCompensationFailed", payload, name)
    tx.activity(name, "compensation_failed", error=f"{event.error_type}: {message}")
    tx.emit(Notify("on_compensation_failed", name))
    advance(tx)


def on_compensation_timeout(tx: Tx, name: str, attempt: int) -> None:
    """An attempt ran past its timeout: cancel it (advisory) and count it as failed."""
    if _running(tx, name, attempt) is None:
        return
    tx.emit(CancelCompensation(name, attempt))
    on_compensation_failed(tx, CompensationFailed(name, "TimeoutError", "", attempt))


def on_compensation_retry_due(tx: Tx, name: str, attempt: int) -> None:
    current = tx.get(name) if tx.known(name) else None
    if tx.state.status != "compensating" or current is None:
        return
    if current.status == "compensation_waiting" and current.compensation_attempt + 1 == attempt:
        _run(tx, name, attempt)
