"""
In-Memory Outbox Storage - For testing and development.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._outbox_tenancy import event_visible, resolve_event_tenant
from sagaz.core.storage.interfaces.outbox import OutboxBacklog, OutboxStorage, OutboxStorageError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sagaz.core.outbox.types import OutboxEvent, OutboxStatus


def _get_outbox_status() -> type[OutboxStatus]:
    """Lazy import of OutboxStatus to avoid circular imports."""
    from sagaz.core.outbox.types import OutboxStatus

    return OutboxStatus


def _get_outbox_event() -> type[OutboxEvent]:
    """Lazy import of OutboxEvent to avoid circular imports."""
    from sagaz.core.outbox.types import OutboxEvent

    return OutboxEvent


class InMemoryOutboxStorage(OutboxStorage):
    """
    In-memory implementation of outbox storage for testing.

    Thread-safe for async operations but not for multi-process.

    Events are partitioned by ``tenant_id`` (ADR-020): outside the system scope
    every read, update and delete only sees the current tenant's events.

    Usage:
        >>> storage = InMemoryOutboxStorage()
        >>> event = OutboxEvent(saga_id="123", event_type="Test", payload={})
        >>> await storage.insert(event)
        >>>
        >>> claimed = await storage.claim_batch("worker-1", batch_size=10)
    """

    def __init__(self) -> None:
        """Initialise an empty in-memory outbox with no pending events."""
        self._events: dict[str, OutboxEvent] = {}

    async def insert(
        self,
        event: OutboxEvent,
        connection: Any | None = None,
    ) -> OutboxEvent:
        """Insert event into in-memory storage."""
        resolve_event_tenant(event)
        existing = self._events.get(event.event_id)
        if existing is not None and existing.tenant_id != event.tenant_id:
            msg = f"Event {event.event_id} already exists"
            raise OutboxStorageError(msg)
        self._events[event.event_id] = event
        return event

    def _visible_events(self) -> list[OutboxEvent]:
        """Events of the current tenant (all events in the system scope)."""
        return [event for event in self._events.values() if event_visible(event)]

    def _visible(self, event_id: str) -> OutboxEvent | None:
        event = self._events.get(event_id)
        return event if event is not None and event_visible(event) else None

    async def claim_batch(
        self,
        worker_id: str,
        batch_size: int = 100,
        older_than_seconds: float = 0.0,
    ) -> list[OutboxEvent]:
        """Claim batch of pending events."""
        outbox_status_cls = _get_outbox_status()
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=older_than_seconds)

        claimed: list[OutboxEvent] = []
        for event in self._visible_events():
            if len(claimed) >= batch_size:
                break

            if event.status == outbox_status_cls.PENDING and event.created_at <= cutoff:
                event.status = outbox_status_cls.CLAIMED
                event.worker_id = worker_id
                event.claimed_at = now
                claimed.append(event)

        return claimed

    async def update_status(
        self,
        event_id: str,
        status: OutboxStatus,
        error_message: str | None = None,
        connection: Any | None = None,
        event: OutboxEvent | None = None,
    ) -> OutboxEvent:
        """Update event status."""
        outbox_status_cls = _get_outbox_status()
        stored = self._visible(event_id)
        if not stored:
            msg = f"Event {event_id} not found"
            raise OutboxStorageError(msg)

        stored.status = status

        if status == outbox_status_cls.SENT:
            stored.sent_at = datetime.now(UTC)
        elif status == outbox_status_cls.FAILED:
            stored.retry_count += 1
            stored.last_error = error_message
        elif status == outbox_status_cls.DEAD_LETTER:
            self._apply_dead_letter(stored, error_message, event)
        elif status == outbox_status_cls.PENDING:
            stored.worker_id = None
            stored.claimed_at = None

        return stored

    @staticmethod
    def _apply_dead_letter(
        stored: OutboxEvent, error_message: str | None, event: OutboxEvent | None
    ) -> None:
        """Mirror the COALESCE chain the SQL backends use for dead-lettering."""
        stored.dead_letter_at = (event.dead_letter_at if event else None) or datetime.now(UTC)
        reason = event.dead_letter_reason if event else error_message
        stored.dead_letter_reason = (
            reason or stored.last_error or stored.dead_letter_reason or "max_retries_exceeded"
        )

    async def get_by_id(self, event_id: str) -> OutboxEvent | None:
        """Get event by ID."""
        return self._visible(event_id)

    async def get_events_by_saga(self, saga_id: str) -> list[OutboxEvent]:
        """Get all events for a saga."""
        return [e for e in self._visible_events() if e.saga_id == saga_id]

    async def get_stuck_events(
        self,
        claimed_older_than_seconds: float = 300.0,
    ) -> list[OutboxEvent]:
        """Get stuck events."""
        outbox_status_cls = _get_outbox_status()
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=claimed_older_than_seconds)

        return [
            e
            for e in self._visible_events()
            if e.status == outbox_status_cls.CLAIMED and e.claimed_at and e.claimed_at < cutoff
        ]

    async def release_stuck_events(
        self,
        claimed_older_than_seconds: float = 300.0,
    ) -> int:
        """Release stuck events."""
        outbox_status_cls = _get_outbox_status()
        stuck = await self.get_stuck_events(claimed_older_than_seconds)

        for event in stuck:
            event.status = outbox_status_cls.PENDING
            event.worker_id = None
            event.claimed_at = None

        return len(stuck)

    async def get_pending_count(self) -> int:
        """Get count of pending events."""
        outbox_status_cls = _get_outbox_status()
        return sum(1 for e in self._visible_events() if e.status == outbox_status_cls.PENDING)

    async def get_dead_letter_events(
        self,
        limit: int = 100,
    ) -> list[OutboxEvent]:
        """Get dead letter events."""
        outbox_status_cls = _get_outbox_status()
        return [
            e for e in self._visible_events()[:limit] if e.status == outbox_status_cls.DEAD_LETTER
        ]

    async def get_backlog(self) -> OutboxBacklog:
        """The oldest pending event and the dead letter queue's size and age."""
        status = _get_outbox_status()
        events = self._visible_events()
        pending = [e.created_at for e in events if e.status == status.PENDING]
        dead = [e.dead_letter_at or e.created_at for e in events if e.status == status.DEAD_LETTER]
        return OutboxBacklog(
            oldest_pending_at=min(pending, default=None),
            dead_letter_count=len(dead),
            oldest_dead_letter_at=min(dead, default=None),
        )

    def clear(self) -> None:
        """Clear all events (for testing)."""
        self._events.clear()

    async def count(self) -> int:
        """Count total events."""
        return len(self._visible_events())

    async def export_all(self) -> AsyncIterator[dict[str, Any]]:
        """Export all records for transfer."""
        # Sort by ID
        sorted_events = sorted(self._visible_events(), key=lambda x: x.event_id)
        for event in sorted_events:
            yield event.to_dict()

    async def import_record(self, record: dict[str, Any]) -> None:
        """Import an event without overwriting existing destination state."""
        outbox_event_cls = _get_outbox_event()
        event = outbox_event_cls.from_dict(record)

        existing = await self.get_by_id(event.event_id)
        if existing is not None:
            if existing != event:
                msg = f"Outbox event {event.event_id} already exists with different state"
                raise OutboxStorageError(msg)
            return

        await self.insert(event)

    async def requeue_dead_letter_event(self, event_id: str, force: bool = False) -> OutboxEvent:
        """Move a DLQ event back to PENDING for reprocessing.

        Args:
            event_id: ID of the dead-lettered event to requeue.
            force: When ``True``, bypass the replay-loop guard and allow
                requeueing even if ``replay_count >= max_replays``.

        Raises:
            KeyError: If *event_id* is not found.
            ReplayLoopError: If ``replay_count >= max_replays`` and
                *force* is ``False``.
        """
        from sagaz.core.outbox.types import ReplayLoopError

        max_replays = 3
        outbox_status_cls = _get_outbox_status()
        event = self._visible(event_id)
        if event is None:
            msg = f"Event {event_id} not found"
            raise KeyError(msg)
        if not force and event.replay_count >= max_replays:
            raise ReplayLoopError(
                event_id=event_id,
                replay_count=event.replay_count,
                max_replays=max_replays,
            )
        event.replay_count += 1
        event.status = outbox_status_cls.PENDING
        event.retry_count = 0
        event.dead_letter_at = None
        event.dead_letter_reason = None
        event.worker_id = None
        event.claimed_at = None
        return event

    async def purge_dead_letter_events(
        self,
        older_than: timedelta | None = None,
    ) -> int:
        """Permanently remove DLQ events."""
        outbox_status_cls = _get_outbox_status()
        now = datetime.now(UTC)
        to_delete: list[str] = []
        for event in self._visible_events():
            if event.status != outbox_status_cls.DEAD_LETTER:
                continue
            if older_than is not None:
                dl_at = event.dead_letter_at
                if dl_at is None or (now - dl_at) < older_than:
                    continue
            to_delete.append(event.event_id)
        for eid in to_delete:
            del self._events[eid]
        return len(to_delete)
