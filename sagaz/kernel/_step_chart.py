"""The step chart's transition table, owned by the kernel (ADR-040; ADR-046 section 10, #1121).

The step chart is one saga lifecycle region and one region per step:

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

This module holds the chart as data: the states, the transitions and the persisted state
values, with the functions that read a configuration. The 3.x engine builds its
python-statemachine chart from it (``sagaz.core.execution.step_statechart``), and the
orchestration kernel writes the configuration of the same chart
(``sagaz.kernel._chart_config``).

A completed pivot is a point of no return: its region has no ``compensate`` transition
from ``completed``, and no region has one from ``tainted``. Only ``compensate_pivot``,
sent when forward recovery answers ``COMPENSATE_PIVOT`` (#1138), undoes them: from a
pivot's ``completed`` and from any ``tainted``. A step whose compensation covers a start
(#968) is compensated from ``failed`` and ``executing`` too, so ``failed`` is not final for
it; a pivot only so, since it did not complete.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

STEP_STATES = (
    "pending",
    "executing",
    "completed",
    "failed",
    "compensating",
    "compensated",
    "compensation_failed",
    "tainted",
)
FINAL_STEP_STATES = frozenset({"failed", "compensated", "compensation_failed"})
#: A step region's events: ``(event, source, target)``, in the chart's order.
STEP_EVENTS = (
    ("start", "pending", "executing"),
    ("succeed", "executing", "completed"),
    ("fail", "executing", "failed"),
    ("adopt", "pending", "completed"),
    ("compensate", "completed", "compensating"),
    ("compensated", "compensating", "compensated"),
    ("compensation_failed", "compensating", "compensation_failed"),
    ("taint", "completed", "tainted"),
)
#: The sources ``compensate`` adds for a step whose compensation covers a start (#968).
STARTED_SOURCES = ("failed", "executing")
#: The event that undoes a completed pivot or a tainted step, under ``COMPENSATE_PIVOT``.
COMPENSATE_PIVOT = "compensate_pivot"
LIFECYCLE_STATES = ("executing", "compensating")
FINAL_STATES = ("completed", "rolled_back", "failed")
#: The saga-level events: ``(event, source, target, guard)``; a guard is a chart method.
SAGA_EVENTS: tuple[tuple[str, str, str, str | None], ...] = (
    ("start", "pending", "active", "has_steps"),
    ("succeed", "executing", "completed", None),
    ("fail", "executing", "compensating", "has_completed_steps"),
    ("fail_unrecoverable", "executing", "failed", None),
    ("finish_compensation", "compensating", "rolled_back", None),
    ("compensation_failed", "compensating", "failed", None),
    ("nothing_to_compensate", "executing", "rolled_back", None),
)

#: The bytes a persisted step name keeps as they are (``urllib.parse.quote(safe="")``).
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~")


def _quote(text: str) -> str:
    """*text* percent-encoded as UTF-8, as ``urllib.parse.quote(text, safe="")`` does."""
    return "".join(chr(b) if b in _UNRESERVED else f"%{b:02X}" for b in text.encode())


def step_state_value(step_name: str, sub_state: str | None = None) -> str:
    """The persisted value of a step's region (or of one of its sub-states)."""
    value = f"step/{_quote(step_name)}"
    return value if sub_state is None else f"{value}/{sub_state}"


@dataclass(frozen=True)
class RegionState:
    """A state of a step's region: its sub-state, whether it is initial or final."""

    sub: str
    initial: bool
    final: bool


@dataclass(frozen=True)
class Region:
    """A step's region: its states and its transitions ``(event, source, target)``."""

    name: str
    pivot: bool
    started: bool
    states: tuple[RegionState, ...]
    transitions: tuple[tuple[str, str, str], ...]

    @property
    def value(self) -> str:
        return step_state_value(self.name)

    def fire(self, sub: str, event: str) -> str | None:
        """The sub-state *event* moves *sub* to, or None: the region has no such transition."""
        return next((t for e, s, t in self.transitions if e == event and s == sub), None)


def _region_states(started: bool) -> tuple[RegionState, ...]:
    return tuple(
        RegionState(
            sub,
            initial=sub == "pending",
            final=sub in FINAL_STEP_STATES and not (started and sub == "failed"),
        )
        for sub in STEP_STATES
    )


def region(name: str, pivot: bool = False, started: bool = False) -> Region:
    """The region of the step *name*: a pivot, a step whose compensation covers a start."""
    states = _region_states(started)
    transitions = [
        (event, source, target)
        for event, source, target in STEP_EVENTS
        if not (event == "compensate" and pivot)
    ]
    if started:
        transitions += [("compensate", source, "compensating") for source in STARTED_SOURCES]
    undone = ("completed", "tainted") if pivot else ("tainted",)
    transitions += [(COMPENSATE_PIVOT, source, "compensating") for source in undone]
    return Region(name, pivot, started, states, tuple(transitions))


@lru_cache(maxsize=128)
def chart_regions(
    step_names: tuple[str, ...],
    pivots: frozenset[str] = frozenset(),
    started: frozenset[str] = frozenset(),
) -> tuple[Region, ...]:
    """The regions of a saga with these steps, pivot steps and steps covering a start."""
    if len(set(step_names)) != len(step_names):
        msg = f"step names must be unique, got {list(step_names)}"
        raise ValueError(msg)
    if not pivots <= set(step_names):
        msg = f"pivots must be steps of the saga: {sorted(pivots - set(step_names))}"
        raise ValueError(msg)
    return tuple(region(name, name in pivots, name in started) for name in step_names)


def document_order(regions: Iterable[Region]) -> tuple[str, ...]:
    """Every state value of the chart, in document order (the order a configuration uses)."""
    values = ["pending", "active", "lifecycle", *LIFECYCLE_STATES, "steps"]
    for found in regions:
        values += [found.value, *(step_state_value(found.name, s.sub) for s in found.states)]
    return (*values, *FINAL_STATES)


def lifecycle_state(values: Iterable[str]) -> str:
    """The saga-level state of a configuration: pending, executing, compensating or final."""
    active = set(values)
    for name in (*FINAL_STATES, "compensating", "executing", "pending"):
        if name in active:
            return name
    msg = f"no lifecycle state in configuration {sorted(active)}"
    raise ValueError(msg)


def step_states(step_names: Sequence[str], values: Iterable[str]) -> dict[str, str]:
    """Each step's sub-state in a running configuration (empty once the saga ended)."""
    active = set(values)
    states: dict[str, str] = {}
    for name in step_names:
        for sub in STEP_STATES:
            if step_state_value(name, sub) in active:
                states[name] = sub
    return states


def validate_configuration(step_names: Sequence[str], values: Sequence[str]) -> None:
    """Raise ``ValueError`` unless *values* is a configuration the chart can be in.

    The library restores any set of states it is given; a corrupted or foreign
    configuration must not be, so this checks it is one of the chart's own.
    """
    active = set(values)
    if len(active) == 1 and active <= {"pending", *FINAL_STATES}:
        return
    lifecycle = active & set(LIFECYCLE_STATES)
    expected = {"active", "lifecycle", "steps", *lifecycle}
    if len(lifecycle) != 1:
        msg = f"a running configuration needs exactly one of {LIFECYCLE_STATES}: {sorted(active)}"
        raise ValueError(msg)
    for name in step_names:
        subs = [sub for sub in STEP_STATES if step_state_value(name, sub) in active]
        if len(subs) != 1:
            msg = f"step {name!r} must be in exactly one state, found {subs}"
            raise ValueError(msg)
        expected |= {step_state_value(name), step_state_value(name, subs[0])}
    if active != expected:
        msg = f"unknown or missing states in configuration: {sorted(active ^ expected)}"
        raise ValueError(msg)
