"""
Retention of the webhook records kept in saga storage (see ``cleanup_webhook_status``).

The records are ordinary saga records under the reserved saga name
``__sagaz_webhooks__``, so they are found with ``list_sagas(saga_name=...)`` (which, unlike
``cleanup_completed_sagas``, does not skip reserved names), read with ``load_saga_state`` and
deleted with ``delete_saga_state``: the same on every backend, with no schema or index of
its own. The listing is filtered again by exact name, since backends match it loosely.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.logger import get_logger
from sagaz.core.types import SagaStatus
from sagaz.integrations import webhook_status as ws
from sagaz.integrations._webhook_outcomes import running_on_log

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage

logger = get_logger(__name__)

#: Records listed per ``list_sagas`` call.
_PAGE_SIZE = 500

#: Stored saga statuses a webhook waits for no longer.
_FINISHED = frozenset({SagaStatus.COMPLETED.value}) | ws._FAILED


def _as_datetime(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _expired_record_ids(storage: SagaStorage, cutoff: datetime) -> list[str]:
    """Ids of the webhook records last updated before ``cutoff`` (all listed first)."""
    found: dict[str, None] = {}
    offset = 0
    while True:
        page = await storage.list_sagas(
            saga_name=ws.WEBHOOK_RECORD_SAGA_NAME, limit=_PAGE_SIZE, offset=offset
        )
        for summary in page:
            updated = _as_datetime(summary.get("updated_at"))
            if (
                summary.get("saga_name") == ws.WEBHOOK_RECORD_SAGA_NAME
                and updated is not None
                and updated < cutoff
            ):
                found[str(summary["saga_id"])] = None
        if len(page) < _PAGE_SIZE:
            return list(found)
        offset += _PAGE_SIZE


def _status_value(state: dict[str, Any]) -> object:
    status = state.get("status")
    return status.value if isinstance(status, SagaStatus) else status


async def _is_finished(storage: SagaStorage, record_id: str) -> bool:
    """Whether the webhook of ``record_id`` waits for no saga any more."""
    state = await storage.load_saga_state(record_id)
    context = state.get("context") if isinstance(state, dict) else None
    if not isinstance(context, dict):
        return True
    if context.get("status") == "failed":
        return True
    for saga_id in context.get("saga_ids") or []:
        saga = await storage.load_saga_state(saga_id)
        if isinstance(saga, dict):  # a record left by 2.x
            if _status_value(saga) not in _FINISHED:
                return False
        elif await running_on_log(saga_id):  # since 3.0 its state is on the log (#630)
            return False
    return True


async def cleanup(storage: SagaStorage | None, older_than: datetime | timedelta) -> int:
    """Implementation of :func:`sagaz.integrations.webhook_status.cleanup_webhook_status`."""
    if storage is None:
        return 0
    if isinstance(older_than, timedelta):
        cutoff = datetime.now(UTC) - older_than
    else:
        cutoff = older_than if older_than.tzinfo else older_than.replace(tzinfo=UTC)
    deleted = 0
    with ws._default_tenant():
        for record_id in await _expired_record_ids(storage, cutoff):
            if await _is_finished(storage, record_id) and await storage.delete_saga_state(
                record_id
            ):
                deleted += 1
                correlation_id = record_id.split(":", 1)[1]
                record = ws._webhook_tracking.pop(correlation_id, None)
                if record is not None:
                    ws._forget_sagas(correlation_id, record)
    if deleted:
        logger.info(f"Deleted {deleted} finished webhook status record(s)")
    return deleted
