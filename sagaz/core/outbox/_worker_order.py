"""One saga's events leave the outbox worker in the order they were written (#920).

A batch is published concurrently, but the events of one saga (or choreographed
transaction) one after the other: an event that follows another may be handled only once the
first was published. If one fails and will be retried, the saga's later events of the batch
go back to ``PENDING`` behind it, without spending one of their retries, instead of
overtaking it. One that is dead-lettered does not hold the others.

The order is that of one worker. Two workers on one outbox claim different events, possibly
of the same saga, and nothing orders them between the two.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sagaz.core.outbox._worker_logging import logger
from sagaz.core.outbox.types import OutboxEvent, OutboxStatus
from sagaz.core.tenant import tenant_scope

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces.outbox import OutboxStorage


def by_saga(events: Iterable[OutboxEvent]) -> list[list[OutboxEvent]]:
    """*events*, in order, in one list per tenant and saga."""
    groups: dict[tuple[str, str], list[OutboxEvent]] = {}
    for event in events:
        groups.setdefault((event.tenant_id, event.saga_id), []).append(event)
    return list(groups.values())


class OutboxWorkerOrderMixin:
    """Publishes a claimed batch: sagas concurrently, each saga's events in order."""

    storage: OutboxStorage

    if TYPE_CHECKING:  # provided by OutboxWorker

        async def _process_event(self, event: OutboxEvent) -> bool: ...

    async def _process_claimed(self, events: list[OutboxEvent]) -> int:
        """Process *events*; return how many were processed (published, or failed cleanly)."""
        return sum(await asyncio.gather(*(self._process_saga(saga) for saga in by_saga(events))))

    async def _process_saga(self, events: list[OutboxEvent]) -> int:
        for position, event in enumerate(events):
            try:
                settled = await self._process_event(event)
            except Exception as error:
                logger.error(f"Failed to process event {event.event_id}: {error}")
                await self._hold(events[position + 1 :])
                return position
            if not settled:
                await self._hold(events[position + 1 :])
                return position + 1
        return len(events)

    async def _hold(self, events: list[OutboxEvent]) -> None:
        """Give *events* back, to be claimed again after the one that failed."""
        for event in events:
            try:
                with tenant_scope(event.tenant_id):
                    await self.storage.update_status(
                        event.event_id, OutboxStatus.PENDING, event=event
                    )
            except Exception as error:  # still claimed: released as a stuck event
                logger.error(f"Failed to release event {event.event_id}: {error}")
