"""Outbox listener for reliable event delivery."""

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sagaz.core.outbox.optimistic_publisher import OptimisticPublisher
    from sagaz.core.outbox.types import OutboxEvent
    from sagaz.core.storage.interfaces.outbox import OutboxStorage

from sagaz.core.listeners._base import SagaListener
from sagaz.core.logger import get_logger

logger = get_logger(__name__)


class OutboxSagaListener(SagaListener):
    """
    Publishes saga events to outbox storage for reliable event delivery.

    Events are published with topic format: {saga_name}.{event_type}

    Events belong to the tenant scope the saga runs in (ADR-020): outbox
    storage assigns the current tenant on insert.

    With a ``publisher`` (``SagaConfig`` gives one, set by ``OUTBOX_OPTIMISTIC`` and
    ``OUTBOX_OPTIMISTIC_TIMEOUT_MS``), each event is also published right after its
    insert commits, when the publisher is enabled and its broker is connected in this
    process; an event it does not publish stays pending for the outbox worker (#943).

    Example:
        >>> from sagaz.core.outbox import PostgreSQLOutboxStorage
        >>> storage = PostgreSQLOutboxStorage(conn_string)
        >>>
        >>> class OrderSaga(Saga):
        ...     saga_name = "order-processing"
        ...     listeners = [OutboxSagaListener(storage=storage)]
        >>>
        >>> # Events published:
        >>> # - order-processing.create_order.success
        >>> # - order-processing.completed
    """

    def __init__(
        self,
        storage: "OutboxStorage",
        publish_step_events: bool = True,
        publisher: "OptimisticPublisher | None" = None,
    ) -> None:
        self.storage = storage
        self.publish_step_events = publish_step_events
        self.publisher = publisher
        self._ready = False
        self._ready_lock: asyncio.Lock | None = None

    async def _ensure_ready(self) -> None:
        """Initialize the outbox storage before its first insert (#534).

        A storage derived from ``SagaConfig(storage=..., broker=...)`` was never
        initialized, so every event was dropped. ``initialize()`` is idempotent on
        the outbox storages, so a storage the caller already initialized is fine.
        """
        if self._ready:
            return
        if self._ready_lock is None:
            self._ready_lock = asyncio.Lock()
        async with self._ready_lock:
            if not self._ready:
                initialize = getattr(self.storage, "initialize", None)
                if initialize is not None:
                    await initialize()
                self._ready = True

    async def on_step_success(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], result: Any
    ) -> None:
        if not self.publish_step_events:
            return

        await self._publish_event(
            saga_id=ctx.get("saga_id", "unknown"),
            event_type=f"{saga_name}.{step_name}.success",
            payload={
                "step": step_name,
                "result": result if isinstance(result, dict) else {},
            },
        )

    async def on_step_failure(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        await self._publish_event(
            saga_id=ctx.get("saga_id", "unknown"),
            event_type=f"{saga_name}.{step_name}.failed",
            payload={
                "step": step_name,
                "error": str(error),
                "error_type": type(error).__name__,
            },
        )

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self._publish_event(
            saga_id=saga_id,
            event_type=f"{saga_name}.completed",
            payload={
                "saga_id": saga_id,
                "status": "completed",
            },
        )

    async def on_saga_failed(
        self, saga_name: str, saga_id: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        await self._publish_event(
            saga_id=saga_id,
            event_type=f"{saga_name}.failed",
            payload={
                "saga_id": saga_id,
                "status": "failed",
                "error": str(error),
            },
        )

    async def on_compensation_complete(
        self, saga_name: str, step_name: str, ctx: dict[str, Any]
    ) -> None:
        await self._publish_event(
            saga_id=ctx.get("saga_id", "unknown"),
            event_type=f"{saga_name}.{step_name}.compensated",
            payload={
                "step": step_name,
                "compensated": True,
            },
        )

    async def _publish_event(self, saga_id: str, event_type: str, payload: dict) -> None:
        """Publish event to outbox storage."""
        from sagaz.core.outbox.types import OutboxEvent

        try:
            await self._ensure_ready()
            event = OutboxEvent(
                saga_id=saga_id,
                event_type=event_type,
                payload=payload,
            )
            await self.storage.insert(event)
        except Exception as e:
            logger.error(f"Failed to publish outbox event {event_type} of saga {saga_id}: {e}")
            return
        await self._publish_now(event)

    async def _publish_now(self, event: "OutboxEvent") -> None:
        """Publish the committed ``event`` at once (optimistic sending), if configured.

        A broker this process has not connected is skipped: the worker publishes the
        event. A failed attempt is counted and logged by the publisher; the event then
        stays pending for the worker too.
        """
        publisher = self.publisher
        if publisher is None or not publisher.enabled:
            return
        if not getattr(publisher.broker, "is_connected", True):
            return
        await publisher.publish_after_commit(event)
