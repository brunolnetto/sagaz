"""The forward phase of an orchestrated saga: levels, attempts, retries, timeouts (#1118).

ADR-046 section 3. A level's steps start together, in declaration order. A step's attempt
runs under a ``timeout:<step>:<attempt>`` timer; a failure that may be retried waits on a
``retry:<step>:<attempt>`` timer for the next attempt. A completion or a failure of an
attempt that no longer runs is stale (section 10, answer 1): it changes nothing. When a
level has a failed step, the plan's failure strategy decides what the others do
(``sagaz.kernel._level``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta

from sagaz.kernel._commands import AskRecovery, Notify, RunStep
from sagaz.kernel._events import StepFailed, StepSucceeded
from sagaz.kernel._graph import after_reached_pivot, ancestors, forward_levels
from sagaz.kernel._hooks import call_hook, notify_success
from sagaz.kernel._level import fail_step, settle_level
from sagaz.kernel._outcome import complete
from sagaz.kernel._retry import wait
from sagaz.kernel._tx import Tx, millis
from sagaz.kernel._values import Failure, StepState, Stop

#: Step statuses a new run of the saga passes over (a resume, #716).
_PASSED = frozenset({"completed", "skipped"})


def seconds_text(span: timedelta) -> str:
    """*span* as the 3.x engine writes a timeout in seconds: ``60.0``, ``0.05``."""
    return str(span.total_seconds())


def open_level(tx: Tx, index: int) -> None:
    """Start the steps of level *index* still to run, or complete the saga after the last."""
    levels = forward_levels(tx.plan)
    todo: list[str] = []
    while index < len(levels):
        todo = [name for name in levels[index] if not _passed(tx.get(name))]
        if todo:
            break
        index += 1
    tx.set(level=index)
    if index == len(levels):
        complete(tx)
        return
    for name in todo:
        start_step(tx, name)


def _passed(current: StepState | None) -> bool:
    return current is not None and current.status in _PASSED


def start_step(tx: Tx, step: str) -> None:
    """A new run of *step*: a fresh attempt number and cycle, ``on_step_enter`` first."""
    previous = tx.get(step)
    attempt = 0 if previous is None else previous.attempt + 1
    tx.put(step, StepState("executing", attempt, tx.now, base=attempt))
    if tx.plan.step_chart:  # stored executing before its action runs (#967)
        tx.activity(step, "executing")
    tx.emit(Notify("on_step_enter", step))
    call_hook(tx, "on_enter", step)
    run_attempt(tx, step)


def run_attempt(tx: Tx, step: str) -> None:
    """Run *step*'s current attempt, under its timeout timer."""
    current = tx.update(step, status="executing")
    tx.emit(RunStep(step, current.attempt))
    timeout = tx.spec(step).timeout
    if timeout is not None:
        tx.schedule(f"timeout:{step}:{current.attempt}", tx.now + timeout)


def running_attempt(tx: Tx, step: str, attempt: int) -> StepState | None:
    """*step*'s state if its attempt *attempt* runs now; None makes the outcome stale."""
    current = tx.get(step) if tx.known(step) else None
    if tx.state.status != "executing" or current is None:
        return None
    return current if current.status == "executing" and current.attempt == attempt else None


def on_succeeded(tx: Tx, event: StepSucceeded) -> None:
    current = running_attempt(tx, event.step, event.attempt)
    if current is None:
        return
    step, result = event.step, event.result
    tx.cancel_timer(f"timeout:{step}:{event.attempt}")
    if isinstance(result, Mapping):
        tx.set(context={**tx.state.context, **result})
    pivot = tx.spec(step).pivot or event.pivoted
    tx.update(step, status="completed", pivot=pivot, failure=None)
    tx.set(finished=(*tx.state.finished, step))
    if pivot:
        taint(tx, step)
    duration = millis(tx.now - (current.started_at or tx.now))
    payload = {"step_name": step, "step_result": result, "duration_ms": duration}
    tx.event("StepExecuted", payload, step)
    tx.activity(step, "completed", result=result, duration_ms=duration)
    notify_success(tx, step, result)
    settle_level(tx, open_level)


def taint(tx: Tx, pivot: str) -> None:
    """A reached pivot locks its ancestors from rollback (ADR-023)."""
    for name in ancestors(tx.plan, pivot):
        if tx.get(name) is not None:
            tx.update(name, tainted=True)


def on_failed(tx: Tx, event: StepFailed) -> None:
    current = running_attempt(tx, event.step, event.attempt)
    if current is None:
        return
    tx.cancel_timer(f"timeout:{event.step}:{event.attempt}")
    if event.returned:  # a result the run refused (#729): it ran, so it is compensated
        tx.update(event.step, returned=True)
        fail_step(tx, event.step, _failure(tx, event), event, open_level)
        return
    if event.unstarted:  # in doubt (#569): a compensation covering a start leaves it
        tx.update(event.step, unstarted=True)
    if not event.permanent and _retries_left(tx, current, event.step):
        schedule_retry(tx, event.step, event.retry_after)
        return
    exhausted(tx, event, _failure(tx, event))


def timed_out(tx: Tx, step: str, attempt: int) -> StepFailed:
    """The failure a ``timeout:`` timer stands for; its attempt is cancelled (advisory)."""
    retry = tx.spec(step).retry
    permanent = retry is not None and retry.timeout_permanent
    return StepFailed(step, attempt, "TimeoutError", "", permanent, timeout=True)


def _failure(tx: Tx, event: StepFailed) -> Failure:
    timeout = tx.spec(event.step).timeout
    message = event.message
    if event.timeout and timeout is not None:
        message = f"timed out after {seconds_text(timeout)}s"
    return Failure(event.step, event.attempt, event.error_type, message, event.timeout)


def _max_retries(tx: Tx, step: str) -> int:
    retry = tx.spec(step).retry
    return 0 if retry is None else retry.max_retries


def _retries_left(tx: Tx, current: StepState, step: str) -> bool:
    return current.attempt - current.base < _max_retries(tx, step)


def schedule_retry(tx: Tx, step: str, after: timedelta | None) -> None:
    """Wait before *step*'s next attempt: the error's delay, else the backoff (#973)."""
    current = tx.update(step, status="waiting")
    retry = tx.spec(step).retry
    assert retry is not None  # only a step with retries left waits
    slow = retry.slow_interval
    seconds = wait(
        current.attempt - current.base,
        retry.base.total_seconds(),
        retry.max_delay.total_seconds(),
        after=None if after is None else after.total_seconds(),
        fast_retries=retry.fast_retries,
        slow_interval=None if slow is None else slow.total_seconds(),
    )
    tx.schedule(f"retry:{step}:{current.attempt + 1}", tx.now + timedelta(seconds=seconds))


def on_retry_due(tx: Tx, step: str, attempt: int) -> None:
    current = tx.get(step) if tx.known(step) else None
    if current is None or tx.state.status != "executing" or current.status != "waiting":
        return
    if current.attempt + 1 == attempt:
        tx.update(step, attempt=attempt)
        run_attempt(tx, step)


def exhausted(tx: Tx, event: StepFailed, failure: Failure) -> None:
    """*step*'s attempts of this cycle ran out: stop, ask its handler, or fail it."""
    step = event.step
    current = tx.get(step)
    assert current is not None
    runs = current.runs + _max_retries(tx, step) + 1
    tx.update(step, runs=runs, failure=failure)
    if event.node_status == "forward_recovery":  # its saga waits for a person (#712)
        tx.set(stop=Stop(step, "manual_intervention", runs, reversible=False))
        fail_step(tx, step, failure, event, open_level)
        return
    recovery = tx.spec(step).recovery
    reversible = not after_reached_pivot(tx.plan, tx.state, step)
    if recovery is not None and (not reversible or recovery.before_pivot):
        tx.update(step, status="asking")
        tx.emit(AskRecovery(step, failure))
        return
    fail_step(tx, step, failure, event, open_level)
