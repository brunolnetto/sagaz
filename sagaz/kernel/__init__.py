"""The pure saga kernel of ADR-046: decisions as functions of data (phase 1, #1116).

Nothing under ``sagaz.kernel`` does I/O, reads a clock, mints an id or draws randomness:
an instant is always an argument (``now``). It imports only itself and pure modules of
the standard library (``tests/unit/test_import_layering.py``), and
``scripts/check_side_effects.py`` counts no site in it (``tests/unit/kernel``).

Phase 1 holds the helpers the engines already shared; the modules they came from
delegate here, so their import paths keep working. Phase 2 (#1117) adds the kernel's
vocabulary: the plan, the state, the input events, the commands, the ``step()``
signature, derived ids and the canonical JSON; #1118 adds ``step()``, the orchestration
transitions; #1121 the step chart's transition table and the configuration ``step()``
writes; #1119 the journal of their inputs on the saga log and the state rebuilt from it.
These names are experimental and internal: they are not part of
``sagaz.__all__`` and may change in any 3.x release.
"""

from sagaz.kernel._backoff import delay
from sagaz.kernel._canonical import JSON, dumps, freeze, from_micros, loads, to_micros, utc
from sagaz.kernel._canonical_value import canonical_value
from sagaz.kernel._chart_config import chart_configuration
from sagaz.kernel._codec import (
    commands_from_canonical,
    commands_to_canonical,
    decode,
    encode,
    from_canonical,
    to_canonical,
)
from sagaz.kernel._commands import (
    AskRecovery,
    CallHook,
    CancelCompensation,
    CancelStep,
    CancelTimer,
    Command,
    Notify,
    RunCompensation,
    RunStep,
    ScheduleTimer,
    WriteLog,
)
from sagaz.kernel._events import (
    CompensationFailed,
    CompensationSucceeded,
    HookReturned,
    KernelEvent,
    OperatorResolved,
    OperatorResumed,
    Recovered,
    RecoveryDecided,
    RunCancelled,
    Start,
    StepCancelled,
    StepFailed,
    StepSucceeded,
    TimerFired,
)
from sagaz.kernel._ids import SAGAZ_NAMESPACE, derive_id, mint_id
from sagaz.kernel._journal import RECORD, Logged, LogMismatchError, pending_timers, read_log
from sagaz.kernel._lateness import event_due, is_late, processing_due
from sagaz.kernel._levels import (
    CycleError,
    compensation_levels,
    find_cycle,
    levels,
    reverse_dependencies,
)
from sagaz.kernel._orchestration import step
from sagaz.kernel._rebuild import replay_log, state_from_log
from sagaz.kernel._retry import is_permanent, retry_after, wait
from sagaz.kernel._schema import KernelValue
from sagaz.kernel._step import Step, Transition, check_now
from sagaz.kernel._step_chart import (
    Region,
    chart_regions,
    lifecycle_state,
    step_state_value,
    step_states,
    validate_configuration,
)
from sagaz.kernel._values import (
    EPOCH,
    KERNEL_VERSION,
    CompensationPlan,
    Failure,
    KernelState,
    PlanStep,
    RecoveryPlan,
    RetryPlan,
    SagaPlan,
    StepState,
    Stop,
    empty_state,
)

__all__ = [
    "EPOCH",
    "JSON",
    "KERNEL_VERSION",
    "RECORD",
    "SAGAZ_NAMESPACE",
    "AskRecovery",
    "CallHook",
    "CancelCompensation",
    "CancelStep",
    "CancelTimer",
    "Command",
    "CompensationFailed",
    "CompensationPlan",
    "CompensationSucceeded",
    "CycleError",
    "Failure",
    "HookReturned",
    "KernelEvent",
    "KernelState",
    "KernelValue",
    "LogMismatchError",
    "Logged",
    "Notify",
    "OperatorResolved",
    "OperatorResumed",
    "PlanStep",
    "Recovered",
    "RecoveryDecided",
    "RecoveryPlan",
    "Region",
    "RetryPlan",
    "RunCancelled",
    "RunCompensation",
    "RunStep",
    "SagaPlan",
    "ScheduleTimer",
    "Start",
    "Step",
    "StepCancelled",
    "StepFailed",
    "StepState",
    "StepSucceeded",
    "Stop",
    "TimerFired",
    "Transition",
    "WriteLog",
    "canonical_value",
    "chart_configuration",
    "chart_regions",
    "check_now",
    "commands_from_canonical",
    "commands_to_canonical",
    "compensation_levels",
    "decode",
    "delay",
    "derive_id",
    "dumps",
    "empty_state",
    "encode",
    "event_due",
    "find_cycle",
    "freeze",
    "from_canonical",
    "from_micros",
    "is_late",
    "is_permanent",
    "levels",
    "lifecycle_state",
    "loads",
    "mint_id",
    "pending_timers",
    "processing_due",
    "read_log",
    "replay_log",
    "retry_after",
    "reverse_dependencies",
    "state_from_log",
    "step",
    "step_state_value",
    "step_states",
    "to_canonical",
    "to_micros",
    "utc",
    "validate_configuration",
    "wait",
]
