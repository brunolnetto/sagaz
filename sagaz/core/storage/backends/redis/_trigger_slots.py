"""The trigger limits' slots and rates on Redis (#972, #976).

Each operation is one Lua script, which Redis runs atomically, with the server's
clock (``TIME``) that all replicas share. A key's slots are a sorted set of holders
scored by when their lease expires; its rate is the end of the last reservation.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots

_NOW = "local t = redis.call('TIME') local now = tonumber(t[1]) + tonumber(t[2]) / 1000000 "

_ACQUIRE = (
    _NOW
    + """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZSCORE', KEYS[1], ARGV[1]) or redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[1])
    redis.call('EXPIRE', KEYS[1], math.ceil(tonumber(ARGV[3])) + 60)
    return 1
end
return 0
"""
)

_RENEW = _NOW + "redis.call('ZADD', KEYS[1], 'XX', now + tonumber(ARGV[2]), ARGV[1])"

# Returns the wait as a string (Lua numbers become integers on the way back), or -1.
_RESERVE = (
    _NOW
    + """
local start = tonumber(redis.call('GET', KEYS[1]) or now)
if start < now then start = now end
if start - now > tonumber(ARGV[2]) then return '-1' end
local after = start + tonumber(ARGV[1])
redis.call('SET', KEYS[1], tostring(after), 'EX', math.ceil(after - now) + 60)
return tostring(start - now)
"""
)


class RedisTriggerSlots(TriggerSlots):
    key_prefix: str
    _get_redis: Callable[[], Awaitable[Any]]  # the storage's client

    def _slots_key(self, kind: str, key: str) -> str:
        return f"{self.key_prefix}trigger:{kind}:{key}"

    async def acquire_slot(self, key: str, limit: int, holder: str, lease_seconds: float) -> bool:
        redis = await self._get_redis()
        taken = await redis.eval(
            _ACQUIRE, 1, self._slots_key("slots", key), holder, limit, lease_seconds
        )
        return bool(int(taken))

    async def renew_slot(self, key: str, holder: str, lease_seconds: float) -> None:
        redis = await self._get_redis()
        await redis.eval(_RENEW, 1, self._slots_key("slots", key), holder, lease_seconds)

    async def release_slot(self, key: str, holder: str) -> None:
        redis = await self._get_redis()
        await redis.zrem(self._slots_key("slots", key), holder)

    async def reserve_rate(self, key: str, interval: float, max_wait: float) -> float | None:
        redis = await self._get_redis()
        wait = float(
            await redis.eval(_RESERVE, 1, self._slots_key("rate", key), interval, max_wait)
        )
        return None if wait < 0 else wait
