"""What the asyncio shell runs for the kernel's commands (ADR-046 section 2, #1118).

A step, a compensation and a forward recovery handler run as tasks; each returns the
kernel event of its outcome, and keeps the live value the event stands for (the result,
the exception) for the listeners and the error ``Saga.run()`` raises. Errors are
classified here, on the live exception, as section 2 says: the kernel only reads
``permanent``, ``retry_after`` and the nested saga's outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from sagaz import kernel as k
from sagaz.core.decorators._context import result_problem
from sagaz.core.decorators._forward import StepSkippedError
from sagaz.core.decorators._regions import _call
from sagaz.core.events import json_safe
from sagaz.core.exceptions import SagaDefinitionError, SagaTimeoutError
from sagaz.core.retry import DEFAULT_POLICY
from sagaz.core.types import SagaStatus
from sagaz.kernel import retry_after

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.decorators._execution import ExecutionEngine


@dataclass
class Outcomes:
    """The live values behind the kernel's events, by step and attempt."""

    results: dict[tuple[str, int], object] = field(default_factory=dict)
    errors: dict[tuple[str, int], BaseException] = field(default_factory=dict)
    compensation_errors: dict[str, BaseException] = field(default_factory=dict)


def _node_status(error: BaseException) -> str | None:
    """A nested saga's status, when *error* says its saga stopped or failed (#712)."""
    from sagaz.core.nesting import NodeFailedError, NodeStoppedError

    if isinstance(error, NodeStoppedError):
        return SagaStatus.FORWARD_RECOVERY.value
    if isinstance(error, NodeFailedError) and error.outcome.status is SagaStatus.FAILED:
        return SagaStatus.FAILED.value
    return None


def failed(saga: Saga, step: SagaStepDefinition, attempt: int, error: Exception) -> k.StepFailed:
    """The kernel event of *error*, classified by the step's retry policy (#973)."""
    policy = step.retry or DEFAULT_POLICY
    after = retry_after(error)
    return k.StepFailed(
        step.step_id,
        attempt,
        type(error).__name__,
        str(error),
        policy.is_permanent(error),
        None if after is None else timedelta(seconds=after),
        timeout=isinstance(error, TimeoutError),
        pivoted=step.step_id in saga._node_pivots,
        node_status=_node_status(error),
    )


async def run_step(saga: Saga, outcomes: Outcomes, name: str, attempt: int) -> k.KernelEvent:
    """Run attempt *attempt* of *name* on the live context; its outcome as an event."""
    step = saga._step_registry[name]
    try:
        result = await _call(step.forward_fn, saga._context)
        problem = result_problem(result, saga._context)
        if problem:  # 3.x compensates such a step; the kernel sees a failure (see the PR)
            msg = f"step {name!r} {problem}"
            raise SagaDefinitionError(msg)
    except Exception as error:
        outcomes.errors[(name, attempt)] = error
        return failed(saga, step, attempt, error)
    outcomes.results[(name, attempt)] = result
    pivoted = name in saga._node_pivots
    return k.StepSucceeded(name, attempt, json_safe(result), pivoted=pivoted)


async def run_compensation(
    saga: Saga, outcomes: Outcomes, name: str, attempt: int
) -> k.KernelEvent:
    """Run attempt *attempt* of *name*'s compensation on the live context."""
    step = saga._step_registry[name]
    assert step.compensation_fn is not None
    try:
        await _call(step.compensation_fn, saga._context)
    except Exception as error:
        outcomes.compensation_errors[name] = error
        return k.CompensationFailed(name, type(error).__name__, str(error), attempt)
    return k.CompensationSucceeded(name, attempt)


async def ask_recovery(
    engine: ExecutionEngine, outcomes: Outcomes, name: str, failure: k.Failure
) -> k.KernelEvent:
    """Call *name*'s ``@forward_recovery`` handler with the live error; its answer as an event."""
    handler = engine.saga._forward_recovery_handlers[name]
    error = outcomes.errors.get((name, failure.attempt))
    live = error if isinstance(error, Exception) else TimeoutError()
    action = await engine._ask(handler, name, live)  # its timeout, its logging (#570)
    if action is None:
        return k.RecoveryDecided(name, "", {"reason": engine._stop_reason})
    return k.RecoveryDecided(name, str(action.value))


def step_error(outcomes: Outcomes, current: k.StepState, name: str, timeout: str) -> Exception:
    """The error listeners get for *name*'s failure, as 3.x hands it to them."""
    failure = current.failure
    assert failure is not None
    live = outcomes.errors.get((name, failure.attempt))
    if current.status == "skipped":
        return StepSkippedError(name, live or TimeoutError())
    if failure.timeout:
        timed_out = SagaTimeoutError(f"Step '{name}' timed out after {timeout}s")
        timed_out.__cause__ = live or TimeoutError()
        return timed_out
    return live if isinstance(live, Exception) else RuntimeError(failure.message)
