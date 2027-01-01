"""The input events of an orchestrated saga's kernel (ADR-046 section 3, #1117).

The shell turns every outcome into one of these and hands it to ``step()``. The field
lists follow the ADR; fields it leaves open (``...``) are marked *added*, and mirror the
3.x API they stand for. Payloads are JSON the shell has passed through ``json_safe``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue


class KernelEvent(KernelValue):
    """The base of the input events; the canonical form tags each with ``"type"``."""


@dataclass(frozen=True)
class Start(KernelEvent):
    """Start a transaction; its id comes from the shell (the root id, section 5)."""

    transaction_id: str
    context: Mapping[str, JSON] = field(default_factory=dict)


@dataclass(frozen=True)
class StepSucceeded(KernelEvent):
    """Attempt *attempt* of *step* returned *result*."""

    step: str
    attempt: int
    result: JSON = None


@dataclass(frozen=True)
class StepFailed(KernelEvent):
    """Attempt *attempt* of *step* raised; the shell classified the error (section 2)."""

    step: str
    attempt: int
    error_type: str
    message: str
    permanent: bool
    retry_after: timedelta | None = None


@dataclass(frozen=True)
class StepCancelled(KernelEvent):
    """Attempt *attempt* of *step* stopped after a ``CancelStep``."""

    step: str
    attempt: int


@dataclass(frozen=True)
class TimerFired(KernelEvent):
    """The timer *key* is due; simultaneous timers fire in ``(due_at, key)`` order."""

    key: str


@dataclass(frozen=True)
class CompensationSucceeded(KernelEvent):
    """The compensation of *step* returned."""

    step: str


@dataclass(frozen=True)
class CompensationFailed(KernelEvent):
    """The compensation of *step* raised (``error_type`` and ``message`` added)."""

    step: str
    error_type: str
    message: str


@dataclass(frozen=True)
class RecoveryDecided(KernelEvent):
    """The ``@forward_recovery`` handler of *step* chose *action* (a ``RecoveryAction`` value)."""

    step: str
    action: str
    data: JSON = None


@dataclass(frozen=True)
class OperatorResumed(KernelEvent):
    """An operator resumed a saga in ``forward_recovery`` (fields added: ``resume_forward``)."""

    skip: tuple[str, ...] = ()
    context_update: Mapping[str, JSON] = field(default_factory=dict)
    resumed_by: str = ""
    note: str = ""


@dataclass(frozen=True)
class OperatorResolved(KernelEvent):
    """An operator ended a saga in ``forward_recovery`` (fields added: ``resolve_stored``)."""

    resolution: str
    resolved_by: str = ""
    note: str = ""
    replayed_as: str | None = None


@dataclass(frozen=True)
class Recovered(KernelEvent):
    """The shell restarted: the kernel re-emits what is outstanding (section 2)."""
