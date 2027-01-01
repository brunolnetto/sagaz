"""The saga plan and the kernel state of an orchestrated saga (ADR-046 section 3, #1117).

``SagaPlan`` is the saga's definition as data: the functions stay in the shell, referenced
by step id. ``KernelState`` is the state ``step()`` folds. Both are frozen; their payloads
are read-only JSON (``sagaz.kernel._canonical``). Fields the ADR does not name are marked
*added*; #1118 may extend both shapes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue

#: The version of the state's shape; the canonical state carries it as ``"kernel"``.
KERNEL_VERSION = 1

#: ``last_now`` of a state no event has reached yet (added).
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class RetryPlan(KernelValue):
    """A step's ``RetryPolicy`` as numbers, durations in microseconds (added shape)."""

    max_retries: int
    base: timedelta
    max_delay: timedelta
    fast_retries: int | None = None
    slow_interval: timedelta | None = None


@dataclass(frozen=True)
class PlanStep(KernelValue):
    """One step of a plan: its id, dependencies, pivot flag, timeout and retries (added)."""

    id: str
    depends_on: tuple[str, ...] = ()
    pivot: bool = False
    compensable: bool = True
    timeout: timedelta | None = None
    retry: RetryPlan | None = None


@dataclass(frozen=True)
class SagaPlan(KernelValue):
    """A saga's definition as data (section 1): steps in declaration order and settings.

    ``failure_strategy`` is a ``ParallelFailureStrategy`` value; ``grace`` is the window of
    ``FAIL_FAST_WITH_GRACE``; ``deadline`` is the saga deadline of ``within()``.
    """

    name: str
    steps: tuple[PlanStep, ...]
    failure_strategy: str = "fail_fast"
    grace: timedelta | None = None
    deadline: timedelta | None = None


@dataclass(frozen=True)
class StepState(KernelValue):
    """A step's state: status, attempt, started_at, pivot and tainted (section 3)."""

    status: str
    attempt: int = 0
    started_at: datetime | None = None
    pivot: bool = False
    tainted: bool = False


@dataclass(frozen=True)
class Failure(KernelValue):
    """The first failure of a saga, in declaration order (fields added)."""

    step: str
    attempt: int
    error_type: str
    message: str


@dataclass(frozen=True)
class KernelState(KernelValue):
    """The kernel state of an orchestrated saga, the shape of section 3."""

    transaction_id: str
    status: str
    version: int
    last_now: datetime
    context: Mapping[str, JSON]
    steps: Mapping[str, StepState]
    level: int
    timers: frozenset[str]
    failure: Failure | None
    next_id: int


def empty_state() -> KernelState:
    """The state before ``Start``: pending, no transaction, ``last_now`` at the epoch (added)."""
    return KernelState(
        transaction_id="",
        status="pending",
        version=0,
        last_now=EPOCH,
        context={},
        steps={},
        level=0,
        timers=frozenset(),
        failure=None,
        next_id=0,
    )
