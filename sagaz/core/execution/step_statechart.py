"""StateChart phase 2: a saga chart with one region per step (ADR-040, #190).

With ``Saga(use_step_statechart=True)`` the saga lifecycle and its steps are
orthogonal regions of one chart, so the persisted configuration says where each
step is, not only the saga:

```
pending                                  (initial)
active (parallel)
├── lifecycle: executing ─fail→ compensating
└── steps (parallel)
    └── step/<name>: pending → executing → completed → compensating → compensated
                                   ↘ failed     ↓ taint    ↘ compensation_failed
                                              tainted (locked: an ancestor of a pivot)
                     pending → completed ("adopt": restored or idempotent steps)
completed | rolled_back | failed         (final; the configuration is flat again)
```

Pivot/taint (phase 3, ADR-023): a pivot step's region has no ``compensate``
transition, and a completed step becomes ``tainted`` once a pivot that depends on
it completes. The chart itself refuses to compensate either; only ``compensate_pivot``,
sent when forward recovery answers ``COMPENSATE_PIVOT``, undoes them (#1138).

The saga-level events and guards are phase 1's (``start``, ``succeed``, ``fail``,
``fail_unrecoverable``, ``finish_compensation``, ``compensation_failed``,
``nothing_to_compensate``), with the same runtime contract. Step events are
``s<i>__<event>`` for the step at position ``i``. State values are what gets
persisted: ``step/<percent-encoded name>[/<sub-state>]``, so any step name is safe
and stable.

The states and transitions are data the kernel owns (``sagaz.kernel._step_chart``,
ADR-046 section 10, #1121); this module builds the python-statemachine chart from them,
for validation, diagrams and the 3.x engine. The names below keep their import path.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from statemachine import State
from statemachine.factory import StateMachineMetaclass
from statemachine.state import NestedStateFactory

from sagaz.core.execution.state_machine import _SagaChartBase
from sagaz.kernel._step_chart import (
    FINAL_STATES,
    LIFECYCLE_STATES,
    SAGA_EVENTS,
    STEP_STATES,
    Region,
    chart_regions,
    lifecycle_state,
    step_state_value,
    step_states,
    validate_configuration,
)

__all__ = [
    "FINAL_STATES",
    "LIFECYCLE_STATES",
    "STEP_STATES",
    "build_step_statechart",
    "configuration_values",
    "is_step_chart",
    "lifecycle_state",
    "step_state_value",
    "step_states",
    "validate_configuration",
]


def _step_region(index: int, found: Region) -> Any:
    states = {
        s.sub: State(value=step_state_value(found.name, s.sub), initial=s.initial, final=s.final)
        for s in found.states
    }
    attrs: dict[str, Any] = {f"s{index}_{sub}": state for sub, state in states.items()}
    for event, source, target in found.transitions:
        name = f"s{index}__{event}"
        transition = states[source].to(states[target])
        attrs[name] = attrs[name] | transition if name in attrs else transition
    return NestedStateFactory(
        f"s{index}", (State.Compound,), attrs, name=found.name, value=found.value
    )


@lru_cache(maxsize=128)
def build_step_statechart(
    step_names: tuple[str, ...],
    pivots: frozenset[str] = frozenset(),
    started: frozenset[str] = frozenset(),
) -> type[_SagaChartBase]:
    """The chart class for a saga with these steps and pivot steps (built once, cached).

    *started* are the steps whose compensation covers a step that started (#968): they can
    be compensated from ``failed`` and ``executing`` as well as ``completed``.
    """
    regions = chart_regions(step_names, pivots, started)
    lifecycle_states = {
        name: State(initial=name == LIFECYCLE_STATES[0], value=name) for name in LIFECYCLE_STATES
    }
    lifecycle = NestedStateFactory(
        "lifecycle", (State.Compound,), dict(lifecycle_states), value="lifecycle"
    )
    steps = NestedStateFactory(
        "steps",
        (State.Parallel,),
        {f"s{i}": _step_region(i, found) for i, found in enumerate(regions)},
        value="steps",
    )
    active = NestedStateFactory(
        "active", (State.Parallel,), {"lifecycle": lifecycle, "steps": steps}, value="active"
    )
    pending = State(initial=True, value="pending")
    finals = {name: State(final=True, value=name) for name in FINAL_STATES}
    states = {"pending": pending, "active": active, **lifecycle_states, **finals}
    attrs: dict[str, Any] = {"pending": pending, "active": active, **finals}
    for event, source, target, guard in SAGA_EVENTS:
        attrs[event] = states[source].to(states[target], cond=guard)
    attrs["step_names"] = step_names
    attrs["pivots"] = pivots
    # The metaclass builds a _SagaChartBase subclass.
    return StateMachineMetaclass(  # type: ignore[return-value]
        f"SagaStepChart{len(step_names)}", (_SagaChartBase,), attrs
    )


def is_step_chart(machine: object) -> bool:
    """Whether *machine* is a phase 2 step chart (its class carries the step names)."""
    return isinstance(getattr(type(machine), "step_names", None), tuple)


def configuration_values(machine: Any) -> list[str]:
    """The active state values, in document order (deterministic for persistence)."""
    active = {str(v) for v in machine.configuration_values}
    return [str(value) for value in machine.states_map if str(value) in active]
