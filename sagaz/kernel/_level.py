"""A level with a failed step: the failure strategies and the end of the forward phase (#1118).

ADR-046 section 3, as ``run_level`` does it in 3.x (#567):

- ``fail_fast``: the other steps still at work are cancelled at once;
- ``wait_all``: they run to their end;
- ``fail_fast_grace``: they get the plan's ``grace``, on a ``grace:<level>`` timer, and
  those still at work when it fires are cancelled.

Then the saga fails with the error of the level's first failed step in declaration order,
or with the deadline's: it stops for a person, or compensates. A cancelled step did not
complete; cancellation is advisory (section 10, answer 1).
"""

from __future__ import annotations

from collections.abc import Callable

from sagaz.kernel._commands import CancelStep
from sagaz.kernel._compensation import begin_compensation
from sagaz.kernel._events import StepFailed
from sagaz.kernel._graph import RUNNING, ancestors, forward_levels
from sagaz.kernel._hooks import call_hook, notify_failure
from sagaz.kernel._outcome import stop_saga
from sagaz.kernel._tx import Tx
from sagaz.kernel._values import Failure

OpenLevel = Callable[[Tx, int], None]

FAIL_FAST, WAIT_ALL = "fail_fast", "wait_all"


def _grace_key(level: int) -> str:
    return f"grace:{level}"


def settle_level(tx: Tx, open_level: OpenLevel) -> None:
    """After a step's outcome: open the next level, wait, or fail as the strategy says."""
    index = tx.state.level
    names = forward_levels(tx.plan)[index]
    running = [name for name in names if _status(tx, name) in RUNNING]
    if not any(_status(tx, name) == "failed" for name in names):
        if not running:
            open_level(tx, index + 1)
        return
    if running and _waits(tx, index):
        return
    cancel_running(tx, running)
    tx.cancel_timer(_grace_key(index))
    fail_forward(tx)


def _waits(tx: Tx, index: int) -> bool:
    """Whether the failing level *index* waits for its steps still at work."""
    strategy, grace = tx.plan.failure_strategy, tx.plan.grace
    if strategy == WAIT_ALL:
        return True
    if strategy == FAIL_FAST or not grace:
        return False
    if _grace_key(index) not in tx.state.timers:
        tx.schedule(_grace_key(index), tx.now + grace)
    return True


def _status(tx: Tx, name: str) -> str | None:
    current = tx.get(name)
    return None if current is None else current.status


def on_grace_over(tx: Tx, level: int) -> None:
    """The grace of a failing level is over: cancel what is still at work, then fail."""
    if tx.state.status != "executing" or level != tx.state.level:
        return
    names = forward_levels(tx.plan)[level]
    cancel_running(tx, [name for name in names if _status(tx, name) in RUNNING])
    fail_forward(tx)


def on_deadline(tx: Tx) -> None:
    """The saga's deadline passed while steps run: cancel them, then fail (#568)."""
    if tx.state.status != "executing" or tx.plan.deadline is None:
        return
    order = [spec.id for spec in tx.plan.steps]
    cancel_running(tx, [name for name in order if _status(tx, name) in RUNNING])
    tx.cancel_timer(_grace_key(tx.state.level))
    seconds = format(tx.plan.deadline.total_seconds(), "g")
    message = f"saga '{tx.plan.name}' did not finish within its deadline of {seconds}s"
    fail_forward(tx, Failure("", 0, "SagaTimeoutError", message))


def on_cancelled(tx: Tx) -> None:
    """The run's task was cancelled (#969): cancel the steps at work, then fail.

    Once the saga compensates, the compensation goes on: nothing changes.
    """
    if tx.state.status != "executing":
        return
    order = [spec.id for spec in tx.plan.steps]
    cancel_running(tx, [name for name in order if _status(tx, name) in RUNNING])
    tx.cancel_timer(_grace_key(tx.state.level))
    message = f"saga '{tx.plan.name}' was cancelled"
    fail_forward(tx, Failure("", 0, "SagaCancelledError", message))


def cancel_running(tx: Tx, names: list[str]) -> None:
    """Cancel the steps *names* still at work: their attempts, or their retry timers."""
    for name in names:
        current = tx.get(name)
        assert current is not None
        if current.status == "waiting":
            tx.cancel_timer(f"retry:{name}:{current.attempt + 1}")
        else:
            tx.emit(CancelStep(name, current.attempt))
            tx.cancel_timer(f"timeout:{name}:{current.attempt}")
        tx.update(name, status="cancelled")
        call_hook(tx, "on_exit", name)  # 3.x runs it when the cancelled step ends
        tx.set(finished=(*tx.state.finished, name))


def fail_step(
    tx: Tx, step: str, failure: Failure, event: StepFailed | None, open_level: OpenLevel
) -> None:
    """*step* failed for good: record it, then settle its level."""
    if event is not None and event.pivoted:  # its nested saga reached its pivot (#712)
        tx.update(step, pivot=True)
        for name in ancestors(tx.plan, step):
            if tx.get(name) is not None:
                tx.update(name, tainted=True)
    if event is not None and event.node_status == "failed":
        tx.set(compensation_failed=True)
    tx.update(step, status="failed", failure=failure)
    tx.set(finished=(*tx.state.finished, step))
    if tx.state.failure is None:
        tx.set(failure=failure)
    record_failure(tx, step, failure)
    settle_level(tx, open_level)


def record_failure(tx: Tx, step: str, failure: Failure) -> None:
    """``StepFailed`` and the failed activity, then ``on_step_failure``."""
    payload = {"step_name": step, "error_type": failure.error_type}
    tx.event("StepFailed", {**payload, "error_message": failure.message}, step)
    tx.activity(step, "failed", error=f"{failure.error_type}: {failure.message}")
    notify_failure(tx, step)


def saga_error(tx: Tx) -> Failure:
    """The level's first failed step in declaration order, as the saga's error.

    A timeout fails the saga with a ``SagaTimeoutError`` naming the step, as 3.x does.
    """
    names = forward_levels(tx.plan)[min(tx.state.level, len(forward_levels(tx.plan)) - 1)]
    for name in names:
        current = tx.get(name)
        if current is not None and current.status == "failed" and current.failure is not None:
            found = current.failure
            if found.timeout:
                text = found.message.removeprefix("timed out after ")
                message = f"Step '{name}' timed out after {text}"
                return Failure(name, found.attempt, "SagaTimeoutError", message, timeout=True)
            return found
    return Failure("", 0, "SagaError", "")


def fail_forward(tx: Tx, error: Failure | None = None) -> None:
    """End the forward phase: the saga stops for a person or compensates."""
    tx.cancel_timer("deadline")
    found = saga_error(tx) if error is None else error
    first = tx.state.failure
    step = "" if first is None else first.step
    tx.set(failure=Failure(step, found.attempt, found.error_type, found.message, found.timeout))
    if tx.state.stop is not None:
        stop_saga(tx)
    else:
        begin_compensation(tx)
