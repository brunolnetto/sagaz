"""
Webhook status tracking shared by the FastAPI, Flask and Django integrations.

Each webhook is tracked by its correlation id: its status (``queued``, ``processing``,
``triggered`` or ``failed``), its source, the ids of the sagas it triggered and, if
firing the event failed, the error.

With saga storage configured (``SagaConfig(storage=...)``), that small record is saved
in the storage as a reserved record (saga name :data:`WEBHOOK_RECORD_SAGA_NAME`): it
survives a restart and every process sharing the storage sees it. The outcome of each
triggered saga is this process's when it ran the saga, and otherwise read live from the
saga log (``SagaConfig.saga_log``) when the status is asked for.

Without storage, the record is kept in this process only, in a dictionary bounded to
:data:`DEFAULT_MAX_TRACKED_WEBHOOKS` correlation ids (the least recently written is
evicted first; change the bound with :func:`configure_webhook_status`), and a listener
records the outcome of the sagas this process runs.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar

from sagaz.core.listeners import SagaListener
from sagaz.core.logger import get_logger
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.types import SagaStatus
from sagaz.integrations._base import SagaContextManager
from sagaz.integrations._webhook_outcomes import FAILED as _FAILED
from sagaz.integrations._webhook_outcomes import log_outcomes
from sagaz.integrations._webhook_responses import build_status_response, not_found_response

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage

logger = get_logger(__name__)

__all__ = [
    "DEFAULT_MAX_TRACKED_WEBHOOKS",
    "DEFAULT_WEBHOOK_RETENTION",
    "WEBHOOK_RECORD_SAGA_NAME",
    "build_status_response",
    "cleanup_webhook_status",
    "configure_webhook_status",
    "get_webhook_status",
    "load_webhook_status",
    "not_found_response",
    "process_webhook",
    "webhook_accepted",
]

#: Saga name of the webhook records kept in saga storage.
WEBHOOK_RECORD_SAGA_NAME = f"{RESERVED_SAGA_PREFIX}webhooks__"

#: Correlation ids the in-process fallback keeps before evicting the oldest.
DEFAULT_MAX_TRACKED_WEBHOOKS = 10_000

#: Default age past which :func:`cleanup_webhook_status` deletes finished records.
DEFAULT_WEBHOOK_RETENTION = timedelta(days=7)

#: Fields of a webhook record saved to storage (saga outcomes are read live instead).
_DURABLE_FIELDS = ("status", "saga_ids", "source", "error")

T = TypeVar("T")


class _BoundedDict(OrderedDict[str, T]):
    """A dictionary keeping at most ``max_entries`` keys, evicting the least recently set."""

    def __init__(self, max_entries: int, on_evict: Callable[[str, T], None] | None = None) -> None:
        super().__init__()
        self.max_entries = max_entries
        self._on_evict = on_evict
        self._lock = threading.RLock()

    def __setitem__(self, key: str, value: T) -> None:
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            self.trim()

    def trim(self) -> None:
        with self._lock:
            while len(self) > self.max_entries:
                key, evicted = self.popitem(last=False)
                if self._on_evict is not None:
                    self._on_evict(key, evicted)


#: saga id -> correlation id, for the listener (entries go with their correlation id).
_saga_to_webhook: dict[str, str] = {}


def _forget_sagas(correlation_id: str, record: dict[str, Any]) -> None:
    for saga_id in record.get("saga_ids") or []:
        if _saga_to_webhook.get(saga_id) == correlation_id:
            del _saga_to_webhook[saga_id]


#: correlation id -> webhook record, in this process (the fallback without storage).
_webhook_tracking: _BoundedDict[dict[str, Any]] = _BoundedDict(
    DEFAULT_MAX_TRACKED_WEBHOOKS, on_evict=_forget_sagas
)


def configure_webhook_status(max_entries: int = DEFAULT_MAX_TRACKED_WEBHOOKS) -> None:
    """Set how many correlation ids the in-process fallback keeps (per process)."""
    if max_entries < 1:
        msg = f"max_entries must be at least 1, not {max_entries}"
        raise ValueError(msg)
    _webhook_tracking.max_entries = max_entries
    _webhook_tracking.trim()


def get_webhook_status(correlation_id: str) -> dict[str, Any] | None:
    """The webhook record this process holds for ``correlation_id``, or ``None``.

    This is the in-process view only. :func:`load_webhook_status` also reads saga
    storage, as the status endpoints do.
    """
    return _webhook_tracking.get(correlation_id)


class _WebhookStatusListener(SagaListener):
    """Records the outcome of the sagas this process runs in the in-process records."""

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        record = _local_record_of(saga_id)
        if record is not None:
            record.setdefault("saga_statuses", {})[saga_id] = "completed"

    async def on_saga_failed(
        self, saga_name: str, saga_id: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        record = _local_record_of(saga_id)
        if record is not None:
            record.setdefault("saga_statuses", {})[saga_id] = "failed"
            record.setdefault("saga_errors", {})[saga_id] = str(error)


def _local_record_of(saga_id: str) -> dict[str, Any] | None:
    correlation_id = _saga_to_webhook.get(saga_id)
    return _webhook_tracking.get(correlation_id) if correlation_id else None


def ensure_listener_registered() -> None:
    """Add the webhook status listener to the global config once."""
    from sagaz.core.config import get_config

    config = get_config()
    if not any(isinstance(listener, _WebhookStatusListener) for listener in config.listeners):
        config._listeners.append(_WebhookStatusListener())


# ---------------------------------------------------------------------------
# Saga storage
# ---------------------------------------------------------------------------


def _storage() -> SagaStorage | None:
    from sagaz.core.config import get_config

    return getattr(get_config(), "storage", None)


def _record_id(correlation_id: str) -> str:
    return f"{WEBHOOK_RECORD_SAGA_NAME}:{correlation_id}"


def _default_tenant() -> AbstractContextManager[str]:
    """Webhook records live in the default tenant's partition, as the tenant registry."""
    from sagaz.core.tenant import DEFAULT_TENANT, tenant_scope

    return tenant_scope(DEFAULT_TENANT)


async def _save_record(correlation_id: str, record: dict[str, Any]) -> None:
    storage = _storage()
    if storage is None:
        return
    durable = {key: record[key] for key in _DURABLE_FIELDS if key in record}
    try:
        with _default_tenant():
            await storage.save_saga_state(
                _record_id(correlation_id),
                WEBHOOK_RECORD_SAGA_NAME,
                SagaStatus.COMPLETED,
                [],
                durable,
            )
    except Exception as e:
        logger.warning(f"Could not save webhook status {correlation_id} to storage: {e}")


async def _load_record(storage: SagaStorage, correlation_id: str) -> dict[str, Any] | None:
    try:
        with _default_tenant():
            state = await storage.load_saga_state(_record_id(correlation_id))
    except Exception as e:
        logger.warning(f"Could not load webhook status {correlation_id} from storage: {e}")
        return None
    context = state.get("context") if isinstance(state, dict) else None
    if not isinstance(context, dict) or "status" not in context:
        return None
    record = {key: context[key] for key in _DURABLE_FIELDS if key in context}
    record["saga_ids"] = list(record.get("saga_ids") or [])
    return record


def _saga_error(state: dict[str, Any]) -> str | None:
    for step in state.get("steps") or []:
        if isinstance(step, dict) and step.get("error"):
            return str(step["error"])
    error = state.get("error")
    return str(error) if error else None


async def _live_outcomes(
    storage: SagaStorage, saga_ids: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The finished sagas' outcomes (``completed``/``failed``) and errors, from storage."""
    statuses: dict[str, str] = {}
    errors: dict[str, str] = {}
    for saga_id in saga_ids:
        try:
            state = await storage.load_saga_state(saga_id)
        except Exception as e:
            logger.warning(f"Could not load saga {saga_id} for webhook status: {e}")
            continue
        if not isinstance(state, dict):
            continue
        status = state.get("status")
        value = status.value if isinstance(status, SagaStatus) else status
        if value == SagaStatus.COMPLETED.value:
            statuses[saga_id] = "completed"
        elif value in _FAILED:
            statuses[saga_id] = "failed"
            error = _saga_error(state)
            if error:
                errors[saga_id] = error
    return statuses, errors


async def load_webhook_status(correlation_id: str) -> dict[str, Any] | None:
    """The webhook record of ``correlation_id`` with its sagas' outcomes, or ``None``.

    With saga storage configured, the record is read from it (this process's copy if
    the storage has none). Each saga's outcome is this process's, or read live from the
    saga log.
    """
    storage = _storage()
    local = _webhook_tracking.get(correlation_id) or {}
    stored = await _load_record(storage, correlation_id) if storage is not None else None
    base = stored or local
    if not base:
        return None
    record = {key: base[key] for key in _DURABLE_FIELDS if key in base}
    record["saga_ids"] = list(base.get("saga_ids") or [])
    await _add_outcomes(record, local, storage)
    return record


async def _add_outcomes(
    record: dict[str, Any], local: dict[str, Any], storage: SagaStorage | None
) -> None:
    """Add the sagas' outcomes: this process's, then (taking precedence) the storage's."""
    statuses = dict(local.get("saga_statuses") or {})
    errors = dict(local.get("saga_errors") or {})
    if storage is not None and record["saga_ids"]:
        live_statuses, live_errors = await _live_outcomes(storage, record["saga_ids"])
        statuses.update(live_statuses)
        errors.update(live_errors)
    # Since 3.0 a saga's state is on the saga log only: read the outcomes this process
    # did not see there (#630). The storage read above finds records left by 2.x.
    unknown = [saga_id for saga_id in record["saga_ids"] if saga_id not in statuses]
    if unknown:
        log_statuses, log_errors = await log_outcomes(unknown)
        statuses.update(log_statuses)
        errors.update(log_errors)
    if statuses:
        record["saga_statuses"] = statuses
    if errors:
        record["saga_errors"] = errors


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


async def _update(correlation_id: str, source: str, **fields: Any) -> None:
    record = _webhook_tracking.get(correlation_id)
    if record is None:
        record = {"status": "queued", "saga_ids": [], "source": source}
    record.update(fields)
    _webhook_tracking[correlation_id] = record
    await _save_record(correlation_id, record)


async def webhook_accepted(correlation_id: str, source: str) -> None:
    """Record a webhook as ``queued`` (before answering 202)."""
    _webhook_tracking[correlation_id] = {"status": "queued", "saga_ids": [], "source": source}
    await _save_record(correlation_id, _webhook_tracking[correlation_id])


async def process_webhook(correlation_id: str, source: str, payload: object) -> None:
    """Fire the event and record the sagas it triggered, or the error."""
    from sagaz.core.triggers import fire_event

    await _update(correlation_id, source, status="processing")
    # The sagas started here inherit this scope: their steps and listeners read the id
    # with SagaContextManager.get("correlation_id").
    scope = {**SagaContextManager.get_all(), "correlation_id": correlation_id}
    try:
        with SagaContextManager.scope(**scope):
            saga_ids = list(await fire_event(source, payload))
    except Exception as e:
        await _update(correlation_id, source, status="failed", error=str(e))
        logger.error(f"Webhook {source} ({correlation_id}) processing error: {e}")
        return
    for saga_id in saga_ids:
        _saga_to_webhook[saga_id] = correlation_id
    await _update(correlation_id, source, status="triggered", saga_ids=saga_ids)
    logger.info(f"Webhook {source} ({correlation_id}) triggered sagas: {saga_ids}")


async def cleanup_webhook_status(
    storage: SagaStorage | None = None,
    older_than: datetime | timedelta = DEFAULT_WEBHOOK_RETENTION,
) -> int:
    """Delete the finished webhook records of saga storage last updated before a cutoff.

    ``older_than`` is the cutoff, or an age before now. A record is finished when firing
    the event failed, it triggered no saga, or each saga it triggered is finished
    (completed, failed, rolled back or partially committed) or gone. ``storage`` defaults
    to the configured one. Returns how many records were deleted.
    """
    from sagaz.integrations._webhook_retention import cleanup

    return await cleanup(storage or _storage(), older_than)
