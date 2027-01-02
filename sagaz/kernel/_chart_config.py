"""The step chart configuration of an orchestrated saga's kernel state (#1121).

With ``SagaPlan.step_chart`` the kernel writes the chart's configuration, the value 3.x
keeps in ``Saga.state_configuration``, in each transition that changes it. It is a
function of the state: each step's region is driven from ``pending`` by the chart events
its kernel status stands for, through the transition table of
:mod:`sagaz.kernel._step_chart`. An event the region has no transition for leaves it
where it is, as the 3.x engine sends no such event: a completed pivot and a tainted step
stay done while the saga compensates the others. The kernel compensates them only under
``COMPENSATE_PIVOT``, so their ``compensate`` is the chart's ``compensate_pivot`` (#1138).
"""

from __future__ import annotations

from sagaz.kernel._step_chart import (
    COMPENSATE_PIVOT,
    Region,
    chart_regions,
    document_order,
    step_state_value,
)
from sagaz.kernel._values import KernelState, SagaPlan, StepState

#: The chart state of each ended saga status: 3.x ends a pivot's saga as rolled back, and
#: a saga stopped for a person as failed (``fail_unrecoverable``).
_FINAL = {
    "completed": "completed",
    "rolled_back": "rolled_back",
    "partially_committed": "rolled_back",
    "failed": "failed",
    "forward_recovery": "failed",
}
#: The chart events of the step statuses of the forward phase, from ``pending``.
_FORWARD = {
    "executing": ("start",),
    "waiting": ("start",),
    "asking": ("start",),
    "failed": ("start", "fail"),
    "cancelled": ("start", "fail"),
    "skipped": ("start", "fail"),
}
#: The chart events of the compensation statuses, after the step's forward events.
_COMPENSATION = {
    "compensating": ("compensate",),
    "compensation_waiting": ("compensate",),
    "compensated": ("compensate", "compensated"),
    "compensation_failed": ("compensate", "compensation_failed"),
}


def step_events(current: StepState | None) -> tuple[str, ...]:
    """The chart events that bring a step's region from ``pending`` to *current*."""
    if current is None:
        return ()
    if current.returned:  # its action returned: 3.x moved it to completed (#729)
        return ("start", "succeed", *_COMPENSATION.get(current.status, ()))
    forward = _FORWARD.get(current.status)
    if forward is not None:
        return forward
    if current.failure is not None:  # compensated after it failed: it covers a start
        done: tuple[str, ...] = ("start", "fail")
    else:
        done = ("start", "succeed", "taint") if current.tainted else ("start", "succeed")
    return (*done, *_COMPENSATION.get(current.status, ()))


def region_state(found: Region, current: StepState | None) -> str:
    """The sub-state of *found*'s region for the kernel step state *current*."""
    sub = "pending"
    for event in step_events(current):
        moved = found.fire(sub, event)
        if moved is None and event == "compensate":
            moved = found.fire(sub, COMPENSATE_PIVOT)
        sub = moved or sub
    return sub


def plan_regions(plan: SagaPlan) -> tuple[Region, ...]:
    """The regions of *plan*'s chart: its steps, pivots and steps covering a start."""
    steps = plan.steps
    return chart_regions(
        tuple(spec.id for spec in steps),
        frozenset(spec.id for spec in steps if spec.pivot),
        frozenset(
            spec.id
            for spec in steps
            if spec.compensation is not None and spec.compensation.when == "started"
        ),
    )


def chart_configuration(plan: SagaPlan, state: KernelState) -> tuple[str, ...]:
    """The chart configuration of *state*, in document order."""
    if state.status == "pending":
        return ("pending",)
    final = _FINAL.get(state.status)
    if final is not None:
        return (final,)
    regions = plan_regions(plan)
    active = {"active", "lifecycle", "steps", state.status}
    for found in regions:
        sub = region_state(found, state.steps.get(found.name))
        active |= {found.value, step_state_value(found.name, sub)}
    return tuple(value for value in document_order(regions) if value in active)
