"""Forward recovery and the operators' answers to a stop (ADR-023, ADR-046 section 3, #1118).

A step whose attempts ran out after a reached pivot (or before one, when its handler opts
in with ``before_pivot``) emits ``AskRecovery``. The shell calls the ``@forward_recovery``
handler and returns ``RecoveryDecided``. Its ``action`` is a ``RecoveryAction`` value:

- ``retry`` / ``retry_alt``: a new cycle of attempts, at most the handler's
  ``max_retries`` times; the second may update the context with its ``data``;
- ``skip``: the step failed without a result or a compensation, and the saga goes on;
- ``compensate``: the saga compensates, its pivots and tainted steps included;
- ``manual`` (and retries that ran out, or no usable answer): the saga stops for a person
  in ``forward_recovery``.

Before a pivot, ``skip`` and ``compensate`` are no usable answer (#974). In
``forward_recovery`` the first of ``OperatorResumed`` and ``OperatorResolved`` wins; a
second answer, or one to a saga that is not stopped, is refused: it changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping

from sagaz.kernel._commands import Notify
from sagaz.kernel._events import OperatorResolved, OperatorResumed, RecoveryDecided
from sagaz.kernel._forward import open_level, run_attempt
from sagaz.kernel._graph import after_reached_pivot
from sagaz.kernel._level import fail_step, settle_level
from sagaz.kernel._tx import Tx
from sagaz.kernel._values import Failure, StepState, Stop

RETRY, RETRY_ALT, SKIP = "retry", "retry_alt", "skip"
MANUAL, COMPENSATE = "manual", "compensate"
#: How 3.x resolves a stopped saga (``sagaz.core.events.RESOLUTIONS``).
RESOLUTIONS = ("completed", "partially_committed")


def _asking(tx: Tx, step: str) -> StepState | None:
    current = tx.get(step) if tx.known(step) else None
    if tx.state.status != "executing" or current is None or current.status != "asking":
        return None
    return current


def on_decided(tx: Tx, event: RecoveryDecided) -> None:
    current = _asking(tx, event.step)
    if current is None or current.failure is None:
        return
    step, action, failure = event.step, event.action, current.failure
    recovery = tx.spec(step).recovery
    reversible = not after_reached_pivot(tx.plan, tx.state, step)
    can_retry = recovery is not None and current.recoveries < recovery.max_retries
    if action in (RETRY, RETRY_ALT) and can_retry:
        _retry(tx, step, current, event.data)
    elif action == SKIP and not reversible:
        _skip(tx, step, failure)
    elif action == COMPENSATE and not reversible:
        tx.set(compensate_pivots=True)
        fail_step(tx, step, failure, None, open_level)
    else:
        tx.set(stop=Stop(step, _reason(action, reversible, event.data), current.runs, reversible))
        fail_step(tx, step, failure, None, open_level)


def _retry(tx: Tx, step: str, current: StepState, data: object) -> None:
    """A new cycle of attempts: the handler's retries count, the attempts start again."""
    if isinstance(data, Mapping):
        tx.set(context={**tx.state.context, **data})
    attempt = current.attempt + 1
    tx.update(step, attempt=attempt, base=attempt, recoveries=current.recoveries + 1)
    run_attempt(tx, step)


def _skip(tx: Tx, step: str, failure: Failure) -> None:
    """The step failed and the saga goes on; 3.x records it as a ``StepSkippedError``."""
    original = "" if failure.timeout else failure.message
    message = f"step '{step}' skipped by its forward recovery handler: {original}"
    tx.update(step, status="skipped")
    tx.set(finished=(*tx.state.finished, step), failure=None)
    tx.event("StepFailed", {"step_name": step, "error_type": "StepSkippedError",
                            "error_message": message}, step)  # fmt: skip
    tx.activity(step, "failed", error=f"StepSkippedError: {message}")
    tx.emit(Notify("on_step_failure", step))
    settle_level(tx, open_level)


def _reason(action: str, reversible: bool, data: object) -> str:
    """Why the saga stops, as ``SagaStoppedForRecovery.reason`` says it."""
    if action in (RETRY, RETRY_ALT):
        return "retries_exhausted"
    if action == MANUAL:
        return "manual_intervention"
    if action in (SKIP, COMPENSATE) and reversible:
        return "invalid_answer"
    reason = data.get("reason") if isinstance(data, Mapping) else None
    return reason if isinstance(reason, str) and reason else "invalid_answer"


def on_resumed(tx: Tx, event: OperatorResumed) -> None:
    """A person resumes the stopped saga: skipped steps never run, the stopped one again."""
    state = tx.state
    if state.status != "forward_recovery" or state.stop is None:
        return
    context = {**state.context, **event.context_update}
    payload = {
        "failed_step": state.stop.step,
        "resumed_by": event.resumed_by,
        "skipped_steps": list(event.skip),
        "context_update": dict(event.context_update),
        "note": event.note,
    }
    tx.set(context=context, stop=None, failure=None, started_at=tx.now)
    tx.event("SagaResumed", payload)
    tx.change_status("executing", context=True)
    for name in event.skip:
        if tx.known(name):
            tx.put(name, StepState("skipped"))
    open_level(tx, 0)


def on_resolved(tx: Tx, event: OperatorResolved) -> None:
    """A person ends the stopped saga as *resolution*: the work was done, or left undone."""
    if tx.state.status != "forward_recovery" or event.resolution not in RESOLUTIONS:
        return
    payload = {
        "resolution": event.resolution,
        "resolved_by": event.resolved_by,
        "note": event.note,
        "replayed_as": event.replayed_as,
    }
    tx.set(stop=None)
    tx.event("SagaResolved", payload)
    tx.change_status(event.resolution)
