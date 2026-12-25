"""Redelivering the entries a Redis Streams consumer read and never acknowledged (#630).

A consumer that dies in a handler leaves its entry in the group's pending entries list.
``XREADGROUP ... >`` never returns it again, so :class:`Pending` takes it back:

- :meth:`Pending.claim` takes the group's entries idle for ``claim_min_idle_ms`` or more
  (``XPENDING ... IDLE`` then ``XCLAIM``, Redis 6.2 or later), whoever read them: a
  restarted process under the same consumer name, or another replica of the group when
  the consumer never comes back. An entry already delivered ``max_deliveries`` times is
  not handled again: it is copied to ``dead_letter_stream`` (when set), logged and
  acknowledged.
- :meth:`Pending.touch` resets the idle time of the entries this consumer is still
  handling (``XCLAIM ... JUSTID``, which counts no delivery), every ``claim_interval_ms``,
  so a slow but live handler, or the rest of a batch waiting behind it, is never taken.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import redis.asyncio as aioredis
    from redis.typing import FieldT, StreamIdT

    from sagaz.choreography.buses._redis_config import RedisStreamsBusConfig

logger = logging.getLogger(__name__)

__all__ = ["Entry", "Pending"]

#: A stream entry: its id and its fields.
Entry = tuple[bytes, dict[bytes, bytes]]


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


class Pending:
    """The pending entries of one consumer group, seen by one of its consumers."""

    def __init__(self, client: aioredis.Redis, config: RedisStreamsBusConfig, group: str) -> None:
        self._client = client
        self._config = config
        self._group = group

    async def claim(self, stream: str) -> list[Entry]:
        """The group's entries idle long enough, now this consumer's, to handle again.

        At most ``read_count`` per call: the rest stays idle for the next one. Entries
        over ``max_deliveries`` and entries deleted from the stream are acknowledged
        instead of returned.
        """
        config = self._config
        idle = await self._client.xpending_range(
            stream,
            self._group,
            min="-",
            max="+",
            count=config.read_count,
            idle=config.claim_min_idle_ms,
        )
        if not idle:
            return []
        deliveries = {_text(row["message_id"]): int(row["times_delivered"]) for row in idle}
        claimed = await self._client.xclaim(
            stream,
            self._group,
            config.consumer_name,
            config.claim_min_idle_ms,
            [row["message_id"] for row in idle],
        )
        entries: list[Entry] = []
        for msg_id, fields in claimed:
            if fields is None:  # deleted from the stream (Redis 6.2 returns it empty)
                await self._client.xack(stream, self._group, msg_id)
            elif deliveries.get(_text(msg_id), 0) >= config.max_deliveries:
                await self.dead_letter(stream, msg_id, fields, deliveries[_text(msg_id)])
            else:
                entries.append((msg_id, fields))
        return entries

    async def dead_letter(
        self, stream: str, msg_id: bytes, fields: dict[bytes, bytes], deliveries: int
    ) -> None:
        """Stop redelivering *msg_id*: copy it to the dead-letter stream, log, acknowledge."""
        target = self._config.dead_letter_stream
        if target is not None:
            copy: dict[FieldT, FieldT] = dict(fields.items())
            copy.update(
                {
                    "dead_letter_stream": stream,
                    "dead_letter_id": _text(msg_id),
                    "dead_letter_deliveries": str(deliveries),
                }
            )
            await self._client.xadd(
                target, copy, maxlen=self._config.max_stream_length, approximate=True
            )
        logger.error(
            "Redis Streams entry %s of %s was delivered %d times without being acknowledged "
            "(max_deliveries=%d): %s, not delivered again",
            _text(msg_id),
            stream,
            deliveries,
            self._config.max_deliveries,
            f"moved to {target}" if target else "acknowledged",
        )
        await self._client.xack(stream, self._group, msg_id)

    async def touch(self, stream: bytes | str, ids: list[bytes]) -> set[bytes]:
        """Reset the idle time of *ids*; those still pending, the rest were acknowledged."""
        if not ids:
            return set()
        kept = await self._client.xclaim(
            stream,
            self._group,
            self._config.consumer_name,
            0,
            cast("list[StreamIdT]", ids),
            justid=True,
        )
        still = {_text(msg_id) for msg_id in kept}
        return {msg_id for msg_id in ids if _text(msg_id) in still}
