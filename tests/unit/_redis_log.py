"""A Redis saga log on fakeredis, for the store fixtures that run on every backend."""

from __future__ import annotations

from sagaz.core.storage.saga_log.redis import RedisSagaLogStore


def redis_log() -> RedisSagaLogStore:
    """A Redis saga log on an in-process fake server of its own."""
    import fakeredis

    return RedisSagaLogStore(client=fakeredis.FakeAsyncRedis())
