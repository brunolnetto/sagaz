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
from typing import TYPE_CHECKING, Any

from sagaz.core.events import SagaEvent, SagaFailed, SagaRolledBack, StepFailed
from sagaz.core.exceptions import SagaPersistenceError
from sagaz.core.logger import get_logger

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.storage.event_store import SagaEventRecorder

logger = get_logger("sagaz.core.decorators")


class _EventSourcingMixin:
    """Records a run's events when its saga is event-sourced; a no-op otherwise."""

    saga: Saga
    _needs_forward_recovery: str | None

    def _init_event_sourcing(self) -> None:
        # Set by run() for event-sourced sagas.
        self._recorder: SagaEventRecorder | None = None
        self._failed_step: str | None = None
        self._compensation_failed = False
        self._started = time.monotonic()
        # Required writes that failed while the run was already failing (#688).
        self._unrecorded: list[SagaPersistenceError] = []

    async def _open_recorder(self, saga_name: str) -> None:
        """Start recording events if the saga is event-sourced (ADR-033)."""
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
        if step is not None and step.region is not None:
            fields["metadata"] = {"region": step.region}  # where the step ran (ADR-034)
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

    async def _record_outcome(self, error: Exception) -> None:
        # A saga that stopped to be recovered forward is recorded as failed, and a partially
        # committed one as rolled back: the event stream has no event of its own for them.
        if self._compensation_failed or self._needs_forward_recovery is not None:
            await self._record_after_failure(
                SagaFailed,
                error_message=f"{type(error).__name__}: {error}",
                duration_ms=self._elapsed_ms(),
            )
        else:
            await self._record_after_failure(SagaRolledBack, duration_ms=self._elapsed_ms())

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
