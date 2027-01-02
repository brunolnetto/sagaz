"""How an orchestrated saga ends: its last rows and status (ADR-046 section 3, #1118).

The rows are the 3.x engine's (``docs/reference/saga-lifecycle.md``): ``SagaCompleted``;
``SagaStoppedForRecovery`` (open, ``forward_recovery``); after compensating,
``SagaFailed`` when a compensation failed, ``SagaPartiallyCommitted`` when a reached
pivot stays done, else ``SagaRolledBack``. An end writes the context with its status.
"""

from __future__ import annotations

from sagaz.kernel._commands import Notify
from sagaz.kernel._graph import in_order, reached_pivots
from sagaz.kernel._tx import Tx, millis


def _duration(tx: Tx) -> float:
    return millis(tx.now - tx.state.started_at)


def _error(tx: Tx) -> dict[str, str]:
    failure = tx.state.failure
    if failure is None:
        return {"error_type": "", "error_message": ""}
    return {"error_type": failure.error_type, "error_message": failure.message}


def _failed_step(tx: Tx) -> str:
    failure = tx.state.failure
    return "" if failure is None else failure.step


def complete(tx: Tx) -> None:
    """Every step succeeded (or was skipped): the saga completed."""
    tx.cancel_timer("deadline")
    tx.event("SagaCompleted", {"duration_ms": _duration(tx)})
    tx.change_status("completed", context=True)
    tx.emit(Notify("on_saga_complete"))


def stop_saga(tx: Tx) -> None:
    """Forward recovery stopped: the saga waits for a person, nothing compensated (#570)."""
    stop = tx.state.stop
    assert stop is not None
    payload = {
        "failed_step": stop.step,
        **_error(tx),
        "pivot_steps": in_order(tx.state, reached_pivots(tx.state)),
        "reason": stop.reason,
        "attempts": stop.attempts,
        "duration_ms": _duration(tx),
        "reversible": stop.reversible,
    }
    tx.event("SagaStoppedForRecovery", payload)
    tx.change_status("forward_recovery", context=True)
    tx.emit(Notify("on_saga_failed"))


def finish(tx: Tx) -> None:
    """The compensation is over: the saga failed, committed partially, or rolled back."""
    state = tx.state
    pivots = reached_pivots(state)
    if state.compensation_failed:
        failure = _error(tx)
        message = f"{failure['error_type']}: {failure['error_message']}"
        tx.event("SagaFailed", {"error_message": message, "duration_ms": _duration(tx)})
        status = "failed"
    elif pivots and not state.compensate_pivots:
        tainted = {name for name, current in state.steps.items() if current.tainted}
        payload = {
            "failed_step": _failed_step(tx),
            "pivot_steps": in_order(state, pivots),
            "kept_steps": in_order(state, pivots | tainted),
            "duration_ms": _duration(tx),
            **_error(tx),
        }
        tx.event("SagaPartiallyCommitted", payload)
        status = "partially_committed"
    else:
        tx.event("SagaRolledBack", {"duration_ms": _duration(tx)})
        status = "rolled_back"
    tx.change_status(status, context=True)
    tx.emit(Notify("on_saga_failed"))
