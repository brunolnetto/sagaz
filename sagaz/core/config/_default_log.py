"""The saga log a config's sagas record on when it names none (3.0)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore


class DefaultSagaLogMixin:
    """``default_saga_log``: an in-memory saga log, one per config and its copies."""

    _default_saga_log: Any

    @property
    def default_saga_log(self) -> SagaLogStore:
        """The in-memory saga log sagas record on when no ``saga_log`` is set.

        It lives as long as the process: in production, give ``saga_log`` a database.
        """
        if self._default_saga_log is None:
            from sagaz.core.storage.saga_log import InMemorySagaLogStore

            self._default_saga_log = InMemorySagaLogStore()
        log: SagaLogStore = self._default_saga_log
        return log
