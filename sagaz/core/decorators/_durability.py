"""Saving a declarative saga's state, and what happens when it fails (#534, #535).

- **Start:** the saga is created in storage with an atomic insert. A ``saga_id``
  that already exists raises :class:`SagaAlreadyExistsError` before any step runs,
  so a retried request cannot charge twice.
- **Progress:** the state is saved after each level of steps (after each step,
  in a sequential saga), so a crash leaves a record of what already ran.
- **Failures to save** raise :class:`SagaPersistenceError`: a saga that cannot
  record its progress stops (and compensates what ran). With
  ``SagaConfig(tolerate_persistence_errors=True)`` they are logged instead, as
  before 2.4.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from sagaz.core.decorators._stored_run import HANDLER_SKIPPED, RESUMED, STOPPED
from sagaz.core.exceptions import SagaAlreadyExistsError, SagaPersistenceError
from sagaz.core.logger import get_logger
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.decorators._step_ledger import StepLedger
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

logger = get_logger("sagaz.core.decorators")


class _DurabilityMixin:
    """Saves the saga state for the execution engine."""

    saga: Saga
    _ledger: StepLedger
    _needs_forward_recovery: str | None
    _handler_skipped: set[str]
    _resumed: dict[str, Any] | None
    allow_rerun: bool = False
    """Run an existing ``saga_id`` again (``Saga.run(..., allow_rerun=True)``)."""

    if TYPE_CHECKING:

        def _get_saga_name(self) -> str: ...

        def _configuration_to_store(self) -> list[str] | None: ...

    def _storage(self) -> SagaStorage | None:
        return self.saga._config.storage if self.saga._config else None

    def _tolerates_storage_errors(self) -> bool:
        return getattr(self.saga._config, "tolerate_persistence_errors", False) is True

    def _state(self, status: SagaStatus) -> tuple[tuple[Any, ...], dict[str, Any]]:
        args = (
            self.saga._saga_id,
            self._get_saga_name(),
            status,
            self._ledger.snapshot(),
            self.saga._context,
        )
        configuration = self._configuration_to_store()
        extra: dict[str, Any] = {"configuration": configuration} if configuration else {}
        metadata = self._resume_metadata()
        if metadata:
            extra["metadata"] = metadata
        return args, extra

    def _resume_metadata(self) -> dict[str, Any]:
        """What a forward resume reads back of this run (#716), in the record's metadata.

        The step that stopped the run, the steps a handler skipped (failed, and passed
        over), and the resume this run continues: so a process that restarts finds it.
        """
        metadata: dict[str, Any] = {}
        stopped = getattr(self, "_needs_forward_recovery", None)
        if stopped is not None:
            metadata[STOPPED] = {
                "failed_step": stopped,
                "stop_id": getattr(self, "_stop_id", ""),
                "reversible": bool(getattr(self, "_stop_reversible", False)),
            }
        handler_skipped = getattr(self, "_handler_skipped", None)  # engines built by hand
        if handler_skipped:
            metadata[HANDLER_SKIPPED] = sorted(handler_skipped)
        resumed = getattr(self, "_resumed", None)
        if resumed is not None:
            metadata[RESUMED] = dict(resumed)
        return metadata

    def _storage_failed(self, phase: str, error: Exception) -> None:
        if self._tolerates_storage_errors():
            logger.warning(f"Failed to persist saga state ({phase}): {error}")
            return
        raise SagaPersistenceError(self.saga._saga_id, phase, error) from error

    async def _persist_new(self) -> None:
        """Take the run's ``saga_id`` in the saga log; refuse one already taken (#535).

        One atomic write claims the run's start marker, so of two concurrent runs with
        one id only one starts. ``SagaStarted`` then records the transaction. A rerun
        (``allow_rerun``) of an existing id goes on: ``SagaStarted`` starts it again.
        """
        from sagaz.core.storage.saga_log import (
            TRANSACTION_MARKER,
            Activity,
            ConcurrencyError,
            LogWrite,
        )

        store = self._log_store()
        if store is None:
            return
        log, saga_id = store.log, self.saga._saga_id
        existing = await log.get_transaction(saga_id)
        if existing is not None and not self.allow_rerun:
            raise SagaAlreadyExistsError(saga_id, existing.status)
        if self.allow_rerun:
            return
        marker = Activity(saga_id, f"{store.participant}:{TRANSACTION_MARKER}",
                          store.participant, TRANSACTION_MARKER, status="started")  # fmt: skip
        try:
            await log.write(LogWrite(claims=[marker]))
        except ConcurrencyError:  # another run of this id started first
            found = await log.get_transaction(saga_id)
            raise SagaAlreadyExistsError(saga_id, found.status if found else None) from None
        except Exception as e:
            self._storage_failed("start", e)

    def _log_store(self) -> SagaLogEventStore | None:
        from sagaz.core.storage.event_store.recorder import event_sourcing_settings
        from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

        settings = event_sourcing_settings(self.saga)
        store = settings[0] if settings else None
        return store if isinstance(store, SagaLogEventStore) else None

        settings = event_sourcing_settings(self.saga)
        store = settings[0] if settings else None
        return store.log if isinstance(store, SagaLogEventStore) else None

    async def _persist(self, status: SagaStatus, phase: str | None = None) -> None:
        """Save the saga state (and the chart configuration, under the step chart).

        One save at a time, each of the state as it is when its turn comes: the steps of
        a parallel level save concurrently, and an earlier state must not be written
        over a later one.
        """
        storage = None  # the saga log is the run's only record (3.0, Decision 6)
        if not storage:
            return
        async with self._saving():
            args, extra = self._state(status)
            try:
                await storage.save_saga_state(*args, **extra)
            except Exception as e:
                self._storage_failed(phase or status.value, e)

    def _saving(self) -> asyncio.Lock:
        lock: asyncio.Lock | None = self.__dict__.get("_save_lock")
        if lock is None:
            lock = self.__dict__["_save_lock"] = asyncio.Lock()
        return lock

    async def _persist_outcome(self, status: SagaStatus, error: BaseException) -> None:
        """Save a failed run's outcome without replacing the exception being raised."""
        try:
            await self._persist(status)
        except SagaPersistenceError as persistence_error:
            logger.error(str(persistence_error))
            error.add_note(f"sagaz: {persistence_error}")
