"""The saga plan and the kernel state of an orchestrated saga (ADR-046 section 3, #1117).

``SagaPlan`` is the saga's definition as data: the functions stay in the shell, referenced
by step id. ``KernelState`` is the state ``step()`` folds. Both are frozen; their payloads
are read-only JSON (``sagaz.kernel._canonical``). Fields the ADR does not name are marked
*added*; #1118 added the compensation and recovery settings, the timers' due times and
what the outcome rows need (``docs/architecture/kernel.md``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue

#: The version of the state's shape; the canonical state carries it as ``"kernel"``.
KERNEL_VERSION = 2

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
    #: The shell's ``RetryPolicy.is_permanent(TimeoutError())``: a timeout is not retried.
    timeout_permanent: bool = False


@dataclass(frozen=True)
class CompensationPlan(KernelValue):
    """A step's compensation as numbers (added): ``@compensate``'s settings.

    ``when`` is ``"completed"`` or ``"started"`` (#968): with ``"started"``, a step that
    failed or was cancelled after it ran is compensated too.
    """

    timeout: timedelta
    max_retries: int
    base: timedelta
    max_delay: timedelta
    when: str = "completed"


@dataclass(frozen=True)
class RecoveryPlan(KernelValue):
    """A step's ``@forward_recovery`` handler as numbers (added): retries and opt-in."""

    max_retries: int
    before_pivot: bool = False


@dataclass(frozen=True)
class PlanStep(KernelValue):
    """One step of a plan: its id, dependencies, pivot flag, timeout and retries (added).

    ``compensation`` is ``None`` for a step without one; ``recovery`` for a step without a
    forward recovery handler.
    """

    id: str
    depends_on: tuple[str, ...] = ()
    pivot: bool = False
    timeout: timedelta | None = None
    retry: RetryPlan | None = None
    compensation: CompensationPlan | None = None
    recovery: RecoveryPlan | None = None
    #: The step's hooks (``on_enter``...): the kernel emits a ``CallHook`` for each (#1120).
    hooks: tuple[str, ...] = ()


@dataclass(frozen=True)
class SagaPlan(KernelValue):
    """A saga's definition as data (section 1): steps in declaration order and settings.

    ``failure_strategy`` is a ``ParallelFailureStrategy`` value; ``grace`` is the window of
    ``FAIL_FAST_WITH_GRACE``; ``deadline`` is the saga deadline of ``within()``.
    ``participant`` names who runs the steps: the log's ``source`` and ``participant``,
    and the participant of every derived id (section 5; added). ``step_chart``: the saga
    runs on the step chart (ADR-040): each step is stored ``executing`` before its action
    runs, and each write carries the chart's configuration when it changes (#1121).
    """

    name: str
    steps: tuple[PlanStep, ...]
    failure_strategy: str = "fail_fast"
    grace: timedelta | None = None
    deadline: timedelta | None = None
    participant: str = "orchestrator"
    step_chart: bool = False


@dataclass(frozen=True)
class Failure(KernelValue):
    """An error as data: the step it belongs to, the attempt, its type and message (added).

    ``timeout`` marks a ``TimeoutError``: the saga then fails with a ``SagaTimeoutError``.
    """

    step: str
    attempt: int
    error_type: str
    message: str
    timeout: bool = False


@dataclass(frozen=True)
class StepState(KernelValue):
    """A step's state: status, attempt, started_at, pivot and tainted (section 3).

    ``attempt`` numbers every run of the step in the transaction, so a completion of an
    earlier attempt is stale; ``base`` is the first attempt of the current cycle (forward
    recovery starts a new one), and the log's attempt is ``attempt - base + 1``. ``pivot``
    is set once the step is a reached pivot (its own, or its nested saga's); ``failure``
    is the error of a step that failed for good, cleared when it completes. Added:
    ``failure``, ``base``, ``runs`` (the attempts ``SagaStoppedForRecovery`` counts),
    ``recoveries`` (the handler's retries used), ``compensation_attempt``, ``returned``
    (its action returned a result the run refused, so it is compensated, #729) and
    ``unstarted`` (it failed without running, so a start does not cover it, #569).
    """

    status: str
    attempt: int = 0
    started_at: datetime | None = None
    pivot: bool = False
    tainted: bool = False
    failure: Failure | None = None
    base: int = 0
    runs: int = 0
    recoveries: int = 0
    compensation_attempt: int = 0
    returned: bool = False
    unstarted: bool = False


@dataclass(frozen=True)
class Stop(KernelValue):
    """Why the saga stops for a person (added): ``SagaStoppedForRecovery``'s fields."""

    step: str
    reason: str
    attempts: int
    reversible: bool


@dataclass(frozen=True)
class KernelState(KernelValue):
    """The kernel state of an orchestrated saga, the shape of section 3.

    ``timers`` maps each scheduled key to its due time, so ``Recovered`` can schedule it
    again. ``failure`` is the saga's error: ``step`` is the first step whose failure was
    recorded (the log's ``failed_step``, "" if none), the type and message are those of
    the first failed step of the level in declaration order, or of the deadline. Added:
    ``started_at``, ``stop``, ``compensate_pivots`` (forward recovery chose
    ``COMPENSATE_PIVOT``), ``compensation_failed`` and ``finished`` (the steps in the
    order their outcome arrived).
    """

    transaction_id: str
    status: str
    version: int
    last_now: datetime
    context: Mapping[str, JSON]
    steps: Mapping[str, StepState]
    level: int
    timers: Mapping[str, datetime]
    failure: Failure | None
    next_id: int
    started_at: datetime = EPOCH
    stop: Stop | None = None
    compensate_pivots: bool = False
    compensation_failed: bool = False
    finished: tuple[str, ...] = ()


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
        timers={},
        failure=None,
        next_id=0,
    )
