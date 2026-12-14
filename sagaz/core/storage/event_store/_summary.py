"""``SagaSummaryProjection``: a saga's state, rebuilt from its events (ADR-033, #57).

Applying a saga's events in order gives its status, the outcome of each step
and the failure, if any. The projection is also what the event store saves as
a snapshot, so loading a long stream only replays the events after the latest
snapshot (:func:`load_projection`).

A saga that fails after a pivot ends ``partially_committed`` (ended) or stops in
``forward_recovery`` (open, waiting for a person): docs/reference/saga-lifecycle.md.
Streams recorded before #720 have neither event and keep their old reading
(``rolled_back`` and ``failed``). A stopped saga leaves ``forward_recovery`` with
``SagaResumed`` (``executing``, same run) or ``SagaResolved`` (``completed`` or
``partially_committed``), and only from it (#715).

Public as :mod:`sagaz.projections.summary`; defined here so that the event-store
recorder, in ``sagaz.core``, does not import ``sagaz.projections`` (#776).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.events import (
    RESOLUTIONS,
    CompensationStarted,
    SagaCompleted,
    SagaEvent,
    SagaFailed,
    SagaPartiallyCommitted,
    SagaResolved,
    SagaResumed,
    SagaRolledBack,
    SagaStarted,
    SagaStoppedForRecovery,
    StepCompensated,
    StepCompensationFailed,
    StepExecuted,
    StepFailed,
)

if TYPE_CHECKING:
    from sagaz.core.storage.event_store._base import SagaEventStore

PENDING, EXECUTING, COMPENSATING, COMPLETED, ROLLED_BACK, FAILED = (
    "pending",
    "executing",
    "compensating",
    "completed",
    "rolled_back",
    "failed",
)
PARTIALLY_COMMITTED, FORWARD_RECOVERY = "partially_committed", "forward_recovery"
#: A step a person chose to skip when resuming: not run, no result, not compensated.
SKIPPED = "skipped"
_MS = timedelta(milliseconds=1)
#: Statuses a saga does not leave on its own. ``forward_recovery`` is not one: it is open.
ENDED = frozenset({COMPLETED, ROLLED_BACK, PARTIALLY_COMMITTED, FAILED})


@dataclass
class StepSummary:
    """What happened to one step."""

    name: str
    status: str = PENDING
    result: Any = None
    error: str | None = None
    duration_ms: float = 0.0


@dataclass
class SagaSummaryProjection:
    """A saga's state as of ``last_sequence``.

    Example::

        projection = SagaSummaryProjection("saga-123")
        for event in await store.load_stream("saga-123"):
            projection.apply(event)
    """

    saga_id: str
    saga_name: str = ""
    tenant_id: str = "default"
    status: str = PENDING
    context: dict[str, Any] = field(default_factory=dict)
    steps: dict[str, StepSummary] = field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: float = 0.0
    failed_step: str | None = None
    error: str | None = None
    #: When the run stopped for forward recovery; ``finished_at`` stays ``None`` (#721).
    stopped_at: str | None = None
    #: Completed pivots that stay done, in completion order (after a pivot only).
    pivot_steps: list[str] = field(default_factory=list)
    #: Steps left done when partially committed: the pivots and their ancestors.
    kept_steps: list[str] = field(default_factory=list)
    #: Why forward recovery stopped (``SagaStoppedForRecovery.reason``).
    recovery_reason: str | None = None
    #: Times the failed step ran before forward recovery stopped, retries included.
    recovery_attempts: int = 0
    #: Times a person resumed the saga from ``forward_recovery`` (``SagaResumed``, #715).
    resumes: int = 0
    #: Who resumed it last, and the steps skipped by every resume.
    resumed_by: str | None = None
    skipped_steps: list[str] = field(default_factory=list)
    #: Who resolved it (``SagaResolved``), the note, and the replay that did the work.
    resolved_by: str | None = None
    resolution_note: str | None = None
    replayed_as: str | None = None
    #: Sequence of the last event applied.
    last_sequence: int = 0
    #: Events applied, including those a snapshot already accounted for.
    event_count: int = 0
    #: Runs started with this saga id (a re-run appends to the same stream).
    runs: int = 0

    def apply(self, event: SagaEvent) -> None:
        """Fold ``event`` into the state. Events already applied are ignored."""
        if event.sequence and event.sequence <= self.last_sequence:
            return
        handler = _HANDLERS.get(type(event))
        if handler is not None:
            handler(self, event)
        self.saga_name = event.saga_name or self.saga_name
        self.tenant_id = event.tenant_id
        self.last_sequence = event.sequence or self.last_sequence + 1
        self.event_count += 1

    @property
    def ended(self) -> bool:
        """True once the saga is in a status it does not leave on its own."""
        return self.status in ENDED

    @property
    def awaiting_recovery(self) -> bool:
        """True when the run stopped for forward recovery: open, waiting for a person."""
        return self.status == FORWARD_RECOVERY

    def _step(self, name: str) -> StepSummary:
        return self.steps.setdefault(name, StepSummary(name))

    def _on_started(self, event: SagaStarted) -> None:
        self.status = EXECUTING
        self.runs += 1
        self.context = dict(event.initial_context)
        self.steps = {}
        self.started_at = event.occurred_at.isoformat()
        self.finished_at = self.stopped_at = None
        self.failed_step = self.error = self.recovery_reason = None
        self.duration_ms = 0.0
        self.pivot_steps, self.kept_steps, self.recovery_attempts = [], [], 0
        self.resumes, self.skipped_steps = 0, []
        self.resumed_by = self.resolved_by = self.resolution_note = self.replayed_as = None

    def _on_step_executed(self, event: StepExecuted) -> None:
        step = self._step(event.step_name)
        step.status, step.result, step.error = COMPLETED, event.step_result, None
        step.duration_ms = event.duration_ms
        if isinstance(event.step_result, dict):
            self.context.update(event.step_result)

    def _on_step_failed(self, event: StepFailed) -> None:
        step = self._step(event.step_name)
        step.status, step.error = FAILED, f"{event.error_type}: {event.error_message}"
        self.failed_step = self.failed_step or event.step_name

    def _on_compensation_started(self, event: CompensationStarted) -> None:
        self.status = COMPENSATING
        self.failed_step = event.failed_step or self.failed_step
        self.error = f"{event.error_type}: {event.error_message}"

    def _on_step_compensated(self, event: StepCompensated) -> None:
        self._step(event.step_name).status = "compensated"

    def _on_step_compensation_failed(self, event: StepCompensationFailed) -> None:
        step = self._step(event.step_name)
        step.status = "compensation_failed"
        step.error = f"{event.error_type}: {event.error_message}"

    def _finish(self, status: str, event: SagaEvent, duration_ms: float) -> None:
        self.status = status
        self.finished_at = event.occurred_at.isoformat()
        self.duration_ms = duration_ms

    def _on_completed(self, event: SagaCompleted) -> None:
        self._finish(COMPLETED, event, event.duration_ms)

    def _on_rolled_back(self, event: SagaRolledBack) -> None:
        self._finish(ROLLED_BACK, event, event.duration_ms)

    def _on_failed(self, event: SagaFailed) -> None:
        self._finish(FAILED, event, event.duration_ms)
        self.error = event.error_message or self.error

    def _after_pivot(self, event: SagaPartiallyCommitted | SagaStoppedForRecovery) -> None:
        self.failed_step = event.failed_step or self.failed_step
        self.error = _error(event.error_type, event.error_message) or self.error
        self.pivot_steps = list(event.pivot_steps)

    def _on_partially_committed(self, event: SagaPartiallyCommitted) -> None:
        self._finish(PARTIALLY_COMMITTED, event, event.duration_ms)
        self._after_pivot(event)
        self.kept_steps = list(event.kept_steps)

    def _on_stopped_for_recovery(self, event: SagaStoppedForRecovery) -> None:
        self.status = FORWARD_RECOVERY
        self.stopped_at = event.occurred_at.isoformat()
        self.duration_ms = event.duration_ms
        self._after_pivot(event)
        self.recovery_reason = event.reason or None
        self.recovery_attempts = event.attempts

    def _on_resumed(self, event: SagaResumed) -> None:
        """The run goes on: the failed step runs again, the skipped ones do not."""
        if self.status != FORWARD_RECOVERY:  # it leaves only forward_recovery
            return
        self.status, self.stopped_at = EXECUTING, None
        self.failed_step = self.error = self.recovery_reason = None
        self.recovery_attempts = 0
        self.resumes += 1
        self.resumed_by = event.resumed_by or None
        self.context.update(event.context_update)
        if event.failed_step in self.steps:
            again = self.steps[event.failed_step]
            again.status, again.error = PENDING, None
        for name in event.skipped_steps:
            self._step(name).status = SKIPPED
            if name not in self.skipped_steps:
                self.skipped_steps.append(name)

    def _on_resolved(self, event: SagaResolved) -> None:
        """A person settled it: ended, the time waited included in its duration."""
        if self.status != FORWARD_RECOVERY or event.resolution not in RESOLUTIONS:
            return
        start = self.started_at
        span = (event.occurred_at - datetime.fromisoformat(start)) / _MS if start else 0.0
        self._finish(event.resolution, event, max(span, self.duration_ms))
        if event.resolution == PARTIALLY_COMMITTED:  # nothing was undone: every done step
            self.kept_steps = [n for n, s in self.steps.items() if s.status == COMPLETED]
        self.resolved_by = event.resolved_by or None
        self.resolution_note = event.note or None
        self.replayed_as = event.replayed_as

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SagaSummaryProjection:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        steps = {
            name: StepSummary(
                **{k: v for k, v in step.items() if k in StepSummary.__dataclass_fields__}
            )
            for name, step in (known.pop("steps", None) or {}).items()
        }
        return cls(**known, steps=steps)


_HANDLERS: dict[type[SagaEvent], Any] = {
    SagaStarted: SagaSummaryProjection._on_started,
    StepExecuted: SagaSummaryProjection._on_step_executed,
    StepFailed: SagaSummaryProjection._on_step_failed,
    CompensationStarted: SagaSummaryProjection._on_compensation_started,
    StepCompensated: SagaSummaryProjection._on_step_compensated,
    StepCompensationFailed: SagaSummaryProjection._on_step_compensation_failed,
    SagaCompleted: SagaSummaryProjection._on_completed,
    SagaRolledBack: SagaSummaryProjection._on_rolled_back,
    SagaFailed: SagaSummaryProjection._on_failed,
    SagaPartiallyCommitted: SagaSummaryProjection._on_partially_committed,
    SagaStoppedForRecovery: SagaSummaryProjection._on_stopped_for_recovery,
    SagaResumed: SagaSummaryProjection._on_resumed,
    SagaResolved: SagaSummaryProjection._on_resolved,
}


def _error(error_type: str, message: str) -> str | None:
    """``"Type: message"``; a resumed compensation records no type, only the message."""
    if error_type and message:
        return f"{error_type}: {message}"
    return error_type or message or None


def build_projection(saga_id: str, events: list[SagaEvent]) -> SagaSummaryProjection:
    """The projection of ``events`` (a full stream, in order)."""
    projection = SagaSummaryProjection(saga_id)
    for event in events:
        projection.apply(event)
    return projection


async def load_projection(store: SagaEventStore, saga_id: str) -> SagaSummaryProjection | None:
    """``saga_id``'s current state: the latest snapshot plus the events after it.

    Returns ``None`` when the saga has no events (in the current tenant scope).
    """
    snapshot = await store.load_latest_snapshot(saga_id)
    if snapshot is None:
        events = await store.load_stream(saga_id)
        return build_projection(saga_id, events) if events else None
    projection = SagaSummaryProjection.from_dict(snapshot.state)
    for event in await store.load_stream_after(saga_id, snapshot.sequence):
        projection.apply(event)
    return projection
