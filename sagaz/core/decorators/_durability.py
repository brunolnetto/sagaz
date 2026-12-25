"""Where a declarative saga's run is recorded, and what happens when that fails (#534).

- **Start:** the run takes its ``saga_id`` in the saga log with one atomic claim. An id
  already taken raises :class:`SagaAlreadyExistsError` before any step runs, so a
  retried request cannot charge twice (#535).
- **Every transition** is one write to the saga log, made by the engine's recorder; a
  write that fails raises :class:`SagaPersistenceError` and stops the run, unless
  ``SagaConfig(tolerate_persistence_errors=True)`` logs it instead.
- ``SagaConfig.storage`` keeps no saga state since 3.0: the run's lease, step
  idempotency keys and other records only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sagaz.core.exceptions import SagaAlreadyExistsError, SagaPersistenceError
from sagaz.core.logger import get_logger

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

logger = get_logger("sagaz.core.decorators")


class _DurabilityMixin:
    """Takes a run's id in the saga log for the execution engine."""

    saga: Saga
    allow_rerun: bool = False
    """Run an existing ``saga_id`` again (``Saga.run(..., allow_rerun=True)``)."""

    def _storage(self) -> SagaStorage | None:
        """The saga storage: run leases and step keys, never the run's state."""
        return self.saga._config.storage if self.saga._config else None

    def _tolerates_storage_errors(self) -> bool:
        return getattr(self.saga._config, "tolerate_persistence_errors", False) is True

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
