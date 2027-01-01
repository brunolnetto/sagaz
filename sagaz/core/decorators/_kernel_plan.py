"""A declarative saga as a kernel plan, and when the asyncio shell may run it (#1118).

**Experimental.** ``SAGAZ_EXPERIMENTAL_KERNEL=1`` in the environment, or a saga class with
``_kernel_shell = True``, runs ``Saga.run()`` on the asyncio shell of ADR-046
(:mod:`sagaz.core.decorators._kernel_shell`) instead of the 3.x engine. A saga that uses a
feature the shell does not drive yet runs on the 3.x engine whatever the switch says:
:func:`shell_refusal` names the feature. The switch is not part of the public API and may
go away in any 3.x release.

The plan resolves every setting the 3.x engine reads at run time when the run starts:
the config's defaults, the tenant's caps (ADR-020), the retry policy's numbers. The
functions stay in the shell.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import TYPE_CHECKING

import sagaz.core._backoff as _backoff
from sagaz import kernel as k
from sagaz.core.decorators._parallel import failure_strategy, grace_period
from sagaz.core.decorators._snapshots import _replay_config
from sagaz.core.retry import DEFAULT_POLICY
from sagaz.core.tenant import capped_retries, capped_timeout

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.decorators._execution import ExecutionEngine

#: The environment switch of the experimental shell.
SWITCH = "SAGAZ_EXPERIMENTAL_KERNEL"
_HOOKS = ("on_enter", "on_success", "on_failure", "on_exit", "on_compensate")


def shell_wanted(saga: Saga) -> bool:
    """Whether the experimental shell is switched on for *saga*."""
    chosen = getattr(type(saga), "_kernel_shell", None)
    if isinstance(chosen, bool):
        return chosen
    return os.environ.get(SWITCH, "").strip().lower() in ("1", "true", "yes")


def shell_refusal(engine: ExecutionEngine) -> str | None:
    """Why the shell cannot run *engine*'s saga yet, or None when it can."""
    saga, config = engine.saga, engine.saga._config
    if engine.allow_rerun or engine.adopted:
        return "allow_rerun and run_from_snapshot"
    if saga.use_step_statechart:
        return "the step chart (#1121)"
    if _replay_config(config) is not None:
        return "replay snapshots"
    if getattr(getattr(type(saga), "Meta", None), "publish", None) or getattr(
        config, "publish", None
    ):
        return "publication through the outbox"
    return _step_refusal(saga._steps)


def _step_refusal(steps: list[SagaStepDefinition]) -> str | None:
    for step in steps:
        if any(getattr(step, hook) is not None for hook in _HOOKS):
            return f"step {step.step_id!r} has hooks (#1120)"
        if step.idempotency_key is not None or step.region is not None:
            return f"step {step.step_id!r} has an idempotency key or a region"
    return None


def _number(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def _seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def _retry(engine: ExecutionEngine, step: SagaStepDefinition) -> k.RetryPlan:
    config, policy = engine.saga._config, step.retry or DEFAULT_POLICY
    cap = _number(getattr(config, "retry_max_delay", None), _backoff.MAX_DELAY)
    base = engine.saga.retry_backoff_base if policy.base is None else policy.base
    slow = policy.slow_interval
    return k.RetryPlan(
        max_retries=engine._step_retries(step),
        base=_seconds(base),
        max_delay=_seconds(cap if policy.max_delay is None else policy.max_delay),
        fast_retries=policy.fast_retries,
        slow_interval=None if slow is None else _seconds(slow),
        timeout_permanent=policy.is_permanent(TimeoutError()),
    )


def _compensation(saga: Saga, step: SagaStepDefinition) -> k.CompensationPlan | None:
    if step.compensation_fn is None:
        return None
    config = saga._config
    base = step.compensation_backoff_base
    if base is None:
        base = _number(
            getattr(config, "compensation_backoff_base", None), _backoff.COMPENSATION_BASE
        )
    cap = step.compensation_max_delay
    if cap is None:
        cap = _number(getattr(config, "compensation_max_delay", None), _backoff.MAX_DELAY)
    return k.CompensationPlan(
        timeout=_seconds(capped_timeout(step.compensation_timeout_seconds)),
        max_retries=capped_retries(step.compensation_max_retries),
        base=_seconds(base),
        max_delay=_seconds(cap),
        when=step.compensation_when,
    )


def _recovery(saga: Saga, step: SagaStepDefinition) -> k.RecoveryPlan | None:
    handler = saga._forward_recovery_handlers.get(step.step_id)
    if handler is None:
        return None
    meta = handler._saga_forward_recovery_meta
    return k.RecoveryPlan(max_retries=meta.max_retries, before_pivot=meta.before_pivot)


def build_plan(engine: ExecutionEngine, participant: str) -> k.SagaPlan:
    """*engine*'s saga as a plan, its settings resolved now."""
    saga, config = engine.saga, engine.saga._config
    steps = tuple(
        k.PlanStep(
            step.step_id,
            tuple(step.depends_on),
            pivot=step.pivot,
            timeout=_seconds(engine._step_timeout(step)),
            retry=_retry(engine, step),
            compensation=_compensation(saga, step),
            recovery=_recovery(saga, step),
        )
        for step in saga._steps
    )
    strategy = failure_strategy(getattr(config, "failure_strategy", None))
    grace = grace_period(getattr(config, "failure_grace_period", None))
    deadline = engine.deadline
    return k.SagaPlan(
        name=engine._get_saga_name(),
        steps=steps,
        failure_strategy=strategy.value,
        grace=_seconds(grace),
        deadline=None if deadline is None else _seconds(deadline),
        participant=participant,
    )
