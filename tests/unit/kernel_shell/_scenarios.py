"""Sagas the side-by-side comparison runs on the 3.x engine and on the kernel shell (#1118).

Each scenario builds a fresh saga on a config it is given. The step functions decide their
outcome from a per-run counter, and the parallel ones from small pauses, so both engines
see the same order of completions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from sagaz import Saga, SagaConfig
from sagaz.core.execution._pivot_types import RecoveryAction
from sagaz.core.retry import PermanentError, RetryPolicy

Build = Callable[[SagaConfig], Saga]


class DeclinedError(PermanentError):
    """A permanent failure: not retried."""


def ok(result: dict[str, Any] | None = None, pause: float = 0.0):
    async def action(ctx: dict[str, Any]) -> dict[str, Any] | None:
        if pause:
            await asyncio.sleep(pause)
        return result

    return action


def fails(error: Exception, pause: float = 0.0):
    async def action(ctx: dict[str, Any]) -> None:
        if pause:
            await asyncio.sleep(pause)
        raise error

    return action


def flaky(failures: int, error: Exception, result: dict[str, Any] | None = None):
    """Fails *failures* times, then returns *result*."""
    calls = {"n": 0}

    async def action(ctx: dict[str, Any]) -> dict[str, Any] | None:
        calls["n"] += 1
        if calls["n"] <= failures:
            raise error
        return result

    return action


def slow_first(seconds: float, result: dict[str, Any] | None = None):
    """The first attempt takes *seconds* (and times out); later ones return at once."""
    calls = {"n": 0}

    async def action(ctx: dict[str, Any]) -> dict[str, Any] | None:
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(seconds)
        return result

    return action


async def undo(ctx: dict[str, Any]) -> None:
    return None


def answers(*actions: RecoveryAction):
    """A forward recovery handler that answers *actions* in turn, then the last one."""
    given = list(actions)

    def handler(ctx: dict[str, Any], error: Exception) -> RecoveryAction:
        return given.pop(0) if len(given) > 1 else given[0]

    return handler


def _saga(config: SagaConfig) -> Saga:
    return Saga(name="order", config=config)


def sequential_success(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", ok({"charge": "c1"}), undo, depends_on=["reserve"])
    saga.add_step("ship", ok(), depends_on=["charge"])
    return saga


def permanent_failure(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", fails(DeclinedError("declined")), undo, depends_on=["reserve"])
    return saga


def retry_then_success(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", flaky(2, OSError("busy"), {"hold": "h9"}), undo, max_retries=3)
    saga.add_step("charge", ok(), undo, depends_on=["reserve"])
    return saga


def retries_run_out(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok(), undo)
    saga.add_step("charge", fails(OSError("busy")), undo, depends_on=["reserve"], max_retries=2)
    return saga


def timeout_then_retry(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", slow_first(5.0, {"hold": "h9"}), undo, timeout_seconds=0.05)
    saga.add_step("charge", ok(), undo, depends_on=["reserve"])
    return saga


def timeouts_run_out(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok(), undo)
    saga.add_step("charge", ok(pause=5.0), undo, depends_on=["reserve"], timeout_seconds=0.05,
                  max_retries=1)  # fmt: skip
    return saga


def parallel(config: SagaConfig) -> Saga:
    """After ``a``, ``b`` is slow, ``c`` fails at once and ``d`` is quick."""
    saga = _saga(config)
    saga.add_step("a", ok({"a": 1}), undo)
    saga.add_step("b", ok({"b": 2}, pause=0.3), undo, depends_on=["a"])
    saga.add_step("c", fails(DeclinedError("c broke"), pause=0.01), undo, depends_on=["a"])
    saga.add_step("d", ok({"d": 4}, pause=0.03), undo, depends_on=["a"])
    return saga


def compensation_fails(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("a", ok(), fails(OSError("down")), compensation_max_retries=1,
                  compensation_backoff_base=0.001)  # fmt: skip
    saga.add_step("b", ok(), undo, depends_on=["a"])
    saga.add_step("c", fails(DeclinedError("c broke")), undo, depends_on=["b"])
    return saga


def compensation_levels(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("a", ok(), undo)
    saga.add_step("b", ok(pause=0.02), undo, depends_on=["a"])
    saga.add_step("c", ok(), depends_on=["a"])
    saga.add_step("d", ok(), undo, depends_on=["b", "c"])
    saga.add_step("e", fails(DeclinedError("e broke")), undo, depends_on=["d"])
    return saga


def compensate_started(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("a", ok(), undo)
    saga.add_step("b", fails(DeclinedError("b broke")), undo, depends_on=["a"],
                  compensation_when="started")  # fmt: skip
    return saga


def deadline(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.deadline = 0.1
    saga.add_step("a", ok(), undo)
    saga.add_step("b", ok(pause=5.0), undo, depends_on=["a"])
    return saga


def pivot_partially_committed(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok(), undo)
    saga.add_step("charge", ok({"paid": True}), undo, depends_on=["reserve"], pivot=True)
    saga.add_step("ship", fails(DeclinedError("no truck")), undo, depends_on=["charge"])
    return saga


def _recovering(config: SagaConfig, handler: Callable[..., Any], ship: Any) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok(), undo)
    saga.add_step("charge", ok({"paid": True}), undo, depends_on=["reserve"], pivot=True)
    saga.add_step("ship", ship, undo, depends_on=["charge"], forward_recovery=handler)
    saga.add_step("notify", ok(), depends_on=["ship"])
    return saga


def recovery_retry(config: SagaConfig) -> Saga:
    ship = flaky(1, DeclinedError("no truck"), {"carrier": "b"})
    return _recovering(config, answers(RecoveryAction.RETRY), ship)


def recovery_skip(config: SagaConfig) -> Saga:
    return _recovering(config, answers(RecoveryAction.SKIP), fails(DeclinedError("no truck")))


def recovery_compensate_pivot(config: SagaConfig) -> Saga:
    handler = answers(RecoveryAction.COMPENSATE_PIVOT)
    return _recovering(config, handler, fails(DeclinedError("no truck")))


def recovery_manual(config: SagaConfig) -> Saga:
    handler = answers(RecoveryAction.MANUAL_INTERVENTION)
    return _recovering(config, handler, fails(DeclinedError("no truck")))


def recovery_retries_run_out(config: SagaConfig) -> Saga:
    return _recovering(config, answers(RecoveryAction.RETRY), fails(DeclinedError("no truck")))


def retry_policy(config: SagaConfig) -> Saga:
    saga = _saga(config)
    policy = RetryPolicy(max_retries=2, base=0.001, permanent=(KeyError,))
    saga.add_step("a", ok(), undo)
    saga.add_step("b", fails(KeyError("gone")), undo, depends_on=["a"], retry=policy)
    return saga


_FAST = {"failure_strategy": "FAIL_FAST"}
_WAIT = {"failure_strategy": "WAIT_ALL"}
_GRACE = {"failure_strategy": "FAIL_FAST_WITH_GRACE", "failure_grace_period": 0.1}

#: Every scenario, and the config settings it runs with.
SCENARIOS: dict[str, tuple[Build, dict[str, Any]]] = {
    "sequential_success": (sequential_success, {}),
    "permanent_failure": (permanent_failure, {}),
    "retry_then_success": (retry_then_success, {}),
    "retries_run_out": (retries_run_out, {}),
    "timeout_then_retry": (timeout_then_retry, {}),
    "timeouts_run_out": (timeouts_run_out, {}),
    "parallel_fail_fast": (parallel, _FAST),
    "parallel_wait_all": (parallel, _WAIT),
    "parallel_grace_in_window": (parallel, {"failure_grace_period": 2.0}),
    "parallel_grace_expires": (parallel, _GRACE),
    "compensation_fails": (compensation_fails, {}),
    "compensation_levels": (compensation_levels, {}),
    "compensate_started": (compensate_started, {}),
    "deadline": (deadline, {}),
    "pivot_partially_committed": (pivot_partially_committed, {}),
    "recovery_retry": (recovery_retry, {}),
    "recovery_skip": (recovery_skip, {}),
    "recovery_compensate_pivot": (recovery_compensate_pivot, {}),
    "recovery_manual": (recovery_manual, {}),
    "recovery_retries_run_out": (recovery_retries_run_out, {}),
    "retry_policy": (retry_policy, {}),
}

#: Left out on the step chart: its chart refuses to compensate a reached pivot and its
#: tainted ancestors, so under ``COMPENSATE_PIVOT`` the 3.x engine fails their
#: compensations (``TransitionNotAllowed``) where the kernel compensates them.
_NOT_ON_THE_CHART = frozenset({"recovery_compensate_pivot"})

#: The same scenarios on the step chart (ADR-040, #1121): ``use_step_statechart``.
CHART_SCENARIOS: dict[str, tuple[Build, dict[str, Any]]] = {
    f"chart_{name}": (build, {**settings, "use_step_statechart": True})
    for name, (build, settings) in SCENARIOS.items()
    if name not in _NOT_ON_THE_CHART
}
