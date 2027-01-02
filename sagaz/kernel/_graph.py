"""What the orchestration transitions read of a plan's step graph (ADR-046 section 3, #1118).

Every answer is in declaration order, never in the iteration order of a set.
"""

from __future__ import annotations

from sagaz.kernel._levels import compensation_levels, levels
from sagaz.kernel._values import KernelState, SagaPlan, StepState

#: A step still at work in its level: running, waiting to retry, or asking its handler.
RUNNING = frozenset({"executing", "waiting", "asking"})
#: Steps whose compensation ran or runs: they stay in the compensation levels.
_EXECUTED = frozenset(
    {"completed", "compensating", "compensation_waiting", "compensated", "compensation_failed"}
)


def forward_levels(plan: SagaPlan) -> list[list[str]]:
    """The plan's levels of steps, each in declaration order."""
    order = [spec.id for spec in plan.steps]
    return levels(order, {spec.id: spec.depends_on for spec in plan.steps})


def ancestors(plan: SagaPlan, step: str) -> list[str]:
    """The steps *step* depends on, directly or not, in declaration order."""
    deps = {spec.id: spec.depends_on for spec in plan.steps}
    found: set[str] = set()
    pending = list(deps.get(step, ()))
    while pending:
        name = pending.pop()
        if name not in found and name in deps:
            found.add(name)
            pending.extend(deps[name])
    return [spec.id for spec in plan.steps if spec.id in found]


def after_reached_pivot(plan: SagaPlan, state: KernelState, step: str) -> bool:
    """Whether a pivot that was reached is among *step*'s ancestors (#570)."""
    steps = state.steps
    return any(steps[name].pivot for name in ancestors(plan, step) if name in steps)


def covered(plan: SagaPlan, step: str, current: StepState | None) -> bool:
    """Whether *step* is compensated on failure: it has a compensation and it ran.

    A step that failed or was cancelled counts when its compensation covers a start
    (``when="started"``, #968), or when its action returned a result the run refused
    (#729); one its handler skipped does not, nor one that never ran (#569).
    """
    spec = next(s for s in plan.steps if s.id == step)
    if spec.compensation is None or current is None:
        return False
    if current.status in _EXECUTED or current.returned:
        return True
    stopped = current.status in ("failed", "cancelled") and not current.unstarted
    return stopped and spec.compensation.when == "started"


def compensation_order(plan: SagaPlan, state: KernelState) -> list[list[str]]:
    """The compensation levels of the covered steps: the reverse of their dependencies.

    Only steps with a compensation take part, linked by their direct dependencies, as the
    3.x compensation graph links them.
    """
    order = [spec.id for spec in plan.steps if spec.compensation is not None]
    deps = {spec.id: spec.depends_on for spec in plan.steps}
    executed = [name for name in order if covered(plan, name, state.steps.get(name))]
    return compensation_levels(order, deps, executed)


def compensable(plan: SagaPlan, state: KernelState, step: str) -> bool:
    """Whether a covered step is undone: not tainted, and not a reached pivot (ADR-023).

    Forward recovery's ``COMPENSATE_PIVOT`` undoes them all.
    """
    if state.compensate_pivots:
        return True
    current = state.steps[step]
    if current.tainted:
        return False
    spec = next(s for s in plan.steps if s.id == step)
    return not (spec.pivot and current.pivot)


def in_order(state: KernelState, names: set[str]) -> list[str]:
    """The steps among *names* whose outcome arrived, in the order it did."""
    return [name for name in state.finished if name in names]


def reached_pivots(state: KernelState) -> set[str]:
    return {name for name, current in state.steps.items() if current.pivot}
