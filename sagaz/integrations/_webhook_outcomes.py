"""The outcome of a webhook's sagas, read from the saga log (#630).

Since 3.0 the saga log is the only record of a saga's state: saga storage keeps the
webhook records, not the sagas. When the process asked for a webhook's status did not
run its sagas (another replica did, or this one restarted), each saga's outcome is read
from the configured saga log (``SagaConfig.saga_log``, a store or a URL; without one,
the config's in-memory log, which only this process sees).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sagaz.core.logger import get_logger
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from collections.abc import Collection

    from sagaz.core.storage.saga_log import SagaLogStore

logger = get_logger(__name__)

#: Transaction statuses reported as ``failed`` (the saga did not complete).
FAILED = frozenset(
    {SagaStatus.FAILED.value, SagaStatus.ROLLED_BACK.value, SagaStatus.PARTIALLY_COMMITTED.value}
)
#: Transaction statuses a webhook waits for no longer.
FINISHED = FAILED | {SagaStatus.COMPLETED.value}


def configured_saga_log() -> SagaLogStore | None:
    """The saga log the configured sagas record on, or ``None``."""
    from sagaz.core.config import SagaConfig, get_config
    from sagaz.core.storage.saga_log import SagaLogStore

    config = get_config()
    log = getattr(config, "saga_log", None)
    if isinstance(log, str):
        from sagaz.core.storage.event_store.recorder import shared_saga_log

        return shared_saga_log(log)
    if isinstance(log, SagaLogStore):
        return log
    return config.default_saga_log if isinstance(config, SagaConfig) else None


async def _status(log: SagaLogStore, saga_id: str) -> str | None:
    try:
        t = await log.get_transaction(saga_id)
    except Exception as e:
        logger.warning(f"Could not read saga {saga_id} from the saga log for webhook status: {e}")
        return None
    return None if t is None else t.status


async def _error(log: SagaLogStore, saga_id: str) -> str | None:
    """The first error a step of *saga_id* recorded."""
    try:
        activities = await log.activities(saga_id)
    except Exception:
        return None
    return next((a.error for a in activities if a.error), None)


async def log_outcomes(saga_ids: Collection[str]) -> tuple[dict[str, str], dict[str, str]]:
    """The finished sagas' outcomes (``completed``/``failed``) and errors, from the log."""
    log = configured_saga_log()
    statuses: dict[str, str] = {}
    errors: dict[str, str] = {}
    if log is None:
        return statuses, errors
    for saga_id in saga_ids:
        status = await _status(log, saga_id)
        if status == SagaStatus.COMPLETED.value:
            statuses[saga_id] = "completed"
        elif status in FAILED:
            statuses[saga_id] = "failed"
            error = await _error(log, saga_id)
            if error:
                errors[saga_id] = error
    return statuses, errors


async def running_on_log(saga_id: str) -> bool:
    """Whether the saga log has *saga_id* unfinished (or cannot tell: keep its record)."""
    log = configured_saga_log()
    if log is None:
        return False
    try:
        t = await log.get_transaction(saga_id)
    except Exception as e:
        logger.warning(f"Could not read saga {saga_id} from the saga log: {e}")
        return True
    return t is not None and t.status not in FINISHED
