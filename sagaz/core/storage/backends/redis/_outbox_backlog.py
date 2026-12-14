"""
The backlog the outbox worker's metrics poll reads, for ``RedisOutboxStorage`` (#736).

Redis keeps no index by status, so neither question is answered by scanning the
event hashes:

* **Oldest pending event.** PENDING events are the stream entries not yet
  delivered to the consumer group, in insertion order. The first of them, after
  the group's ``last-delivered-id``, whose event is still ``pending`` is the head
  of the queue; its ``created_at`` is read from its metadata hash. That is the
  oldest pending event when events are inserted in the order they were created
  (and retries re-enter at the tail, as they are re-appended).
* **Dead letter queue.** ``update_status`` keeps each tenant's dead-lettered
  event ids in a sorted set, ``{tp}:dlq:index``, scored by ``dead_letter_at``
  (epoch seconds), and removes them on requeue and purge. Its size and lowest
  score are the queue's depth and age. Event hashes expire
  ``event_ttl_seconds`` after their insert, so entries scored before that
  horizon are dropped first. Events dead-lettered before this index existed
  are not in it.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sagaz.core.outbox.types import OutboxStatus
from sagaz.core.storage.backends.redis._outbox_base import logger
from sagaz.core.storage.backends.redis._outbox_pending import RedisOutboxPendingCountMixin
from sagaz.core.storage.interfaces.outbox import OutboxBacklog

if TYPE_CHECKING:
    from collections.abc import Callable

#: Undelivered entries looked at for the head of the queue; entries of events no
#: longer pending (dead-lettered before a claim, expired) are skipped.
_HEAD_WINDOW = 50


def _earliest(values: list[datetime | None]) -> datetime | None:
    return min((value for value in values if value is not None), default=None)


class RedisOutboxBacklogMixin(RedisOutboxPendingCountMixin):
    """``get_backlog`` and the dead letter index it reads."""

    if TYPE_CHECKING:  # the other mixins', in RedisOutboxStorage
        _meta_key: Callable[[str], str]

        @staticmethod
        def _decode_status(value: bytes | str | None) -> OutboxStatus | None: ...

    async def _track_dead_letter(
        self, event_id: str, status: OutboxStatus, previous: OutboxStatus | None, at: str
    ) -> None:
        """Add a dead-lettered event to its tenant's index, or drop one leaving it."""
        key = self._scoped_dlq_index_key()
        if status == OutboxStatus.DEAD_LETTER:
            when = datetime.fromisoformat(at)
            score = (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
            await self._redis.zadd(key, {event_id: score})
        elif previous == OutboxStatus.DEAD_LETTER:
            await self._redis.zrem(key, event_id)

    async def get_backlog(self) -> OutboxBacklog:
        """The oldest pending event and the dead letter queue's size and age."""
        if not self._initialized:
            await self.initialize()
        parts = await self._per_tenant(self._backlog_in_scope)
        return OutboxBacklog(
            oldest_pending_at=_earliest([part.oldest_pending_at for part in parts]),
            dead_letter_count=sum(part.dead_letter_count for part in parts),
            oldest_dead_letter_at=_earliest([part.oldest_dead_letter_at for part in parts]),
        )

    async def _backlog_in_scope(self) -> OutboxBacklog:
        count, oldest = await self._dead_letters_in_scope()
        return OutboxBacklog(
            oldest_pending_at=await self._oldest_pending_in_scope(),
            dead_letter_count=count,
            oldest_dead_letter_at=oldest,
        )

    async def _oldest_pending_in_scope(self) -> datetime | None:
        """``created_at`` of the first entry the consumer group has not delivered."""
        try:
            group = await self._consumer_group_info()
        except Exception as e:  # no stream yet for this tenant
            logger.debug(f"No consumer group to read the outbox lag from: {e}")
            return None
        if group is None:
            return None
        last = self._text(group["last-delivered-id"])
        entries = await self._redis.xrange(
            self._scoped_stream_key(), min=f"({last}", max="+", count=_HEAD_WINDOW
        )
        for _entry_id, fields in entries:
            event_id = fields.get(b"event_id", fields.get("event_id"))
            if event_id is None:
                continue
            status, created = await self._redis.hmget(
                self._meta_key(self._text(event_id)), "status", "created_at"
            )
            if created and self._decode_status(status) == OutboxStatus.PENDING:
                return datetime.fromisoformat(self._text(created))
        return None

    async def _dead_letters_in_scope(self) -> tuple[int, datetime | None]:
        key = self._scoped_dlq_index_key()
        await self._redis.zremrangebyscore(key, "-inf", time.time() - self._event_ttl_seconds)
        count = int(await self._redis.zcard(key))
        head = await self._redis.zrange(key, 0, 0, withscores=True)
        oldest = datetime.fromtimestamp(float(head[0][1]), UTC) if head else None
        return count, oldest
