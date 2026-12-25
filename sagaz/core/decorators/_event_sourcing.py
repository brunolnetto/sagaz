"""Event recording for the declarative saga engine (ADR-033, #57).

On the unified saga log (ADR-041) recording is required (#688): a transition the
log could not record raises :class:`SagaPersistenceError`. At the start, no step
runs; after a step, the saga compensates as for a failed step; at the end, the run
does not return success. Once the run is failing, the events of its failure and
compensation are recorded as far as possible: a write that fails then is logged
and added as a note to the error raised, which stays the original failure.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.events import (
    CompensationStarted,
    SagaEvent,
    SagaFailed,
    SagaPartiallyCommitted,
    SagaRolledBack,
    SagaStoppedForRecovery,
    StepFailed,
)
from sagaz.core.exceptions import SagaPersistenceError
from sagaz.core.logger import get_logger
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.decorators._step_ledger import StepLedger
    from sagaz.core.storage.event_store import SagaEventRecorder

logger = get_logger("sagaz.core.decorators")


class _EventSourcingMixin:
    """Records a run's events on the saga log; a no-op when the saga has none."""

    saga: Saga
    _ledger: StepLedger
    _needs_forward_recovery: str | None
    _stop_reason: str
    _stop_attempts: int
    _stop_reversible: bool
    _compensation_ordered: bool

    if TYPE_CHECKING:

        def _failure_status(self) -> SagaStatus: ...

    def _init_event_sourcing(self) -> None:
        # Set by run() when the saga records on a saga log.
        self._recorder: SagaEventRecorder | None = None
        self._failed_step: str | None = None
        self._compensation_failed = False
        self._started = time.monotonic()
        # Required writes that failed while the run was already failing (#688).
        self._unrecorded: list[SagaPersistenceError] = []

    async def _open_recorder(self, saga_name: str) -> None:
        """Start recording events on the saga's log (ADR-041), if it has one."""
        from sagaz.core.storage.event_store.recorder import (
            SagaEventRecorder,
            event_sourcing_settings,
            recording_required,
        )

        settings = event_sourcing_settings(self.saga)
        if settings is None:
            return
        store, threshold = settings
        self._recorder = SagaEventRecorder(
            store,
            self.saga._saga_id,
            saga_name,
            threshold,
            required=recording_required(store, self.saga._config),
        )
        await self._recorder.open()

    async def _record(self, event_type: type[SagaEvent], **fields: Any) -> None:
        if self._recorder is None:
            return
        step = self.saga._step_registry.get(fields.get("step_name", ""))
        if step is not None:
            metadata: dict[str, Any] = {"attempt": self._ledger.attempt(step.step_id)}
            if step.region is not None:
                metadata["region"] = step.region  # where the step ran (ADR-034)
            fields["metadata"] = metadata
        await self._recorder.record(event_type(self.saga._saga_id, **fields))

    async def _record_after_failure(self, event_type: type[SagaEvent], **fields: Any) -> None:
        """Record an event of a failing run without replacing the failure being handled."""
        try:
            await self._record(event_type, **fields)
        except SagaPersistenceError as error:
            logger.error(str(error))
            self._unrecorded.append(error)

    def _note_unrecorded(self, error: BaseException) -> None:
        """Add the writes that failed during the failure handling as notes on *error*."""
        for unrecorded in self._unrecorded:
            error.add_note(f"sagaz: {unrecorded}")

    def _raise_unrecorded(self) -> None:
        """Raise the first required write that failed, with the others as notes."""
        if not self._unrecorded:
            return
        first, *others = self._unrecorded
        for other in others:
            first.add_note(f"sagaz: {other}")
        raise first

    async def _record_compensation_started(self, error: Exception) -> None:
        """``CompensationStarted``, unless the saga stops for forward recovery (#720)."""
        if self._compensation_ordered:  # recorded as the person's decision (#974)
            return
        if self._needs_forward_recovery is None:  # nothing is compensated then
            await self._record_after_failure(
                CompensationStarted,
                failed_step=self._failed_step or "",
                error_type=type(error).__name__,
                error_message=str(error),
            )

    async def _record_outcome(self, error: Exception) -> None:
        """Record how the failed run ended: the event follows ``_failure_status()``.

        So the event and ``SagaFailedError.status`` agree (docs/reference/saga-lifecycle.md).
        """
        status = self._failure_status()
        failure = {"error_type": type(error).__name__, "error_message": str(error)}
        if status is SagaStatus.FORWARD_RECOVERY:
            await self._record_after_failure(
                SagaStoppedForRecovery,
                failed_step=self._needs_forward_recovery or "",
                pivot_steps=self._done_in_order(self.saga._completed_pivots),
                reason=self._stop_reason,
                attempts=self._stop_attempts,
                duration_ms=self._elapsed_ms(),
                reversible=self._stop_reversible,
                **failure,
            )
        elif status is SagaStatus.FAILED:
            await self._record_after_failure(
                SagaFailed,
                error_message=f"{type(error).__name__}: {error}",
                duration_ms=self._elapsed_ms(),
            )
        elif status is SagaStatus.PARTIALLY_COMMITTED:
            await self._record_after_failure(
                SagaPartiallyCommitted, **self._partially_committed(self._failed_step, failure)
            )
        else:
            await self._record_after_failure(SagaRolledBack, duration_ms=self._elapsed_ms())

    async def _record_resumed_outcome(self, status: SagaStatus) -> None:
        """Record how a resumed compensation (``resume_compensation``) ended."""
        if status is SagaStatus.FAILED:
            await self._record(
                SagaFailed, error_message="resumed compensation failed", duration_ms=0.0
            )
        elif status is SagaStatus.PARTIALLY_COMMITTED:
            failed = next((r for r in self._ledger.snapshot() if r["status"] == "failed"), {})
            failure = {"error_type": "", "error_message": str(failed.get("error") or "")}
            await self._record(
                SagaPartiallyCommitted, **self._partially_committed(failed.get("name"), failure)
            )
        else:
            await self._record(SagaRolledBack, duration_ms=self._elapsed_ms())

    def _partially_committed(
        self, failed_step: str | None, failure: dict[str, str]
    ) -> dict[str, object]:
        """The fields of ``SagaPartiallyCommitted``: what failed, and what stays done."""
        pivots = self.saga._completed_pivots
        return {
            "failed_step": failed_step or "",
            "pivot_steps": self._done_in_order(pivots),
            "kept_steps": self._done_in_order(pivots | self.saga._tainted_steps),
            "duration_ms": self._elapsed_ms(),
            **failure,
        }

    def _done_in_order(self, names: set[str]) -> list[str]:
        """The steps among *names* that ran, in the order they completed."""

        def completed(record: dict[str, Any]) -> str:
            value = record.get("executed_at")
            return value.isoformat() if isinstance(value, datetime) else str(value or "")

        records = [r for r in self._ledger.snapshot() if r["name"] in names]
        return [r["name"] for r in sorted(records, key=completed)]

    def _elapsed_ms(self, since: float | None = None) -> float:
        return round((time.monotonic() - (since or self._started)) * 1000, 3)

    async def _record_step_failure(
        self, step_id: str, error: BaseException, message: str | None = None
    ) -> None:
        self._failed_step = self._failed_step or step_id
        await self._record_after_failure(
            StepFailed,
            step_name=step_id,
            error_type=type(error).__name__,
            error_message=message or str(error),
        )
