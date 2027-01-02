"""``step(plan, state, event, now)``: the orchestration kernel (ADR-046 section 3, #1118).

Each call is one transition. It returns the new state and the commands, led by exactly one
``WriteLog`` with the transition's saga-log rows, then the effect commands in emission
order. Once the transaction exists, the rows start with the transition's journal row
(``sagaz.kernel._journal``, #1119); before ``Start`` the write is ``{}``. An event the
state does not expect, such as a stale completion or a timer that was cancelled, is
journaled and changes nothing else but ``last_now``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from sagaz.kernel._commands import AskRecovery, CancelStep, Notify, RunCompensation, RunStep
from sagaz.kernel._compensation import (
    on_compensated,
    on_compensation_failed,
    on_compensation_retry_due,
    on_compensation_timeout,
)
from sagaz.kernel._events import (
    CompensationFailed,
    CompensationSucceeded,
    HookReturned,
    KernelEvent,
    OperatorResolved,
    OperatorResumed,
    Recovered,
    RecoveryDecided,
    RunCancelled,
    Start,
    StepFailed,
    StepSucceeded,
    TimerFired,
)
from sagaz.kernel._forward import (
    on_failed,
    on_retry_due,
    on_succeeded,
    open_level,
    running_attempt,
    timed_out,
)
from sagaz.kernel._hooks import on_hook_returned
from sagaz.kernel._journal import record_input
from sagaz.kernel._level import on_cancelled, on_deadline, on_grace_over
from sagaz.kernel._recovery import on_decided, on_resolved, on_resumed
from sagaz.kernel._step import Transition, check_now
from sagaz.kernel._tx import Tx
from sagaz.kernel._values import KernelState, SagaPlan


def step(plan: SagaPlan, state: KernelState, event: KernelEvent, now: datetime) -> Transition:
    """The transition of *state* on *event* at *now*, under *plan*."""
    tx = Tx(plan, state, check_now(state, now))
    handler = _HANDLERS.get(type(event))
    if handler is not None:
        handler(tx, event)
    record_input(tx, event)
    return tx.result()


def _start(tx: Tx, event: Start) -> None:
    if tx.state.status != "pending":
        return
    tx.set(transaction_id=event.transaction_id, context=event.context, started_at=tx.now)
    tx.insert(event.context)
    tx.event("SagaStarted", {"initial_context": event.context})
    tx.emit(Notify("on_saga_start"))
    if tx.plan.deadline is not None:
        tx.schedule("deadline", tx.now + tx.plan.deadline)
    open_level(tx, 0)


def _timer(tx: Tx, event: TimerFired) -> None:
    key = event.key
    if key not in tx.state.timers:  # cancelled, or already fired: nothing to do
        return
    tx.fired(key)
    kind, _, rest = key.partition(":")
    if kind == "deadline":
        on_deadline(tx)
    elif kind == "grace":
        on_grace_over(tx, int(rest))
    else:
        name, _, attempt = rest.rpartition(":")
        _STEP_TIMERS[kind](tx, name, int(attempt))


def _step_timeout(tx: Tx, name: str, attempt: int) -> None:
    if running_attempt(tx, name, attempt) is not None:
        tx.emit(CancelStep(name, attempt))
        on_failed(tx, timed_out(tx, name, attempt))


_STEP_TIMERS: dict[str, Callable[[Tx, str, int], None]] = {
    "timeout": _step_timeout,
    "retry": on_retry_due,
    "compensation-timeout": on_compensation_timeout,
    "compensation-retry": on_compensation_retry_due,
}


def _cancelled(tx: Tx, event: RunCancelled) -> None:
    on_cancelled(tx)


def _recovered(tx: Tx, event: Recovered) -> None:
    """The shell restarted: run again what was running, and schedule the timers again."""
    for spec in tx.plan.steps:
        current = tx.get(spec.id)
        if current is None:
            continue
        if current.status == "executing":
            tx.emit(RunStep(spec.id, current.attempt))
        elif current.status == "asking" and current.failure is not None:
            tx.emit(AskRecovery(spec.id, current.failure))
        elif current.status == "compensating":
            tx.emit(RunCompensation(spec.id, current.compensation_attempt))
    timers = tx.state.timers
    for key in sorted(timers, key=lambda k: (timers[k], k)):
        tx.schedule(key, timers[key])


#: The handler of each event type; each takes the event of its own type.
_HANDLERS: dict[type[KernelEvent], Callable[[Tx, Any], None]] = {
    Start: _start,
    TimerFired: _timer,
    Recovered: _recovered,
    StepSucceeded: on_succeeded,
    StepFailed: on_failed,
    CompensationSucceeded: on_compensated,
    CompensationFailed: on_compensation_failed,
    RecoveryDecided: on_decided,
    OperatorResumed: on_resumed,
    OperatorResolved: on_resolved,
    HookReturned: on_hook_returned,
    RunCancelled: _cancelled,
}
