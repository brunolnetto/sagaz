"""The trigger limits' slots and rates on PostgreSQL (#972, #976).

A slot is taken under a transaction-level advisory lock on its key, so replicas that
ask at once are served one after the other. Times are the database's clock, which all
replicas share. The tables carry no tenant: a trigger's limit is the same for all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sagaz.core.storage.backends.postgresql._schema_version import apply_schema
from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots

if TYPE_CHECKING:
    import asyncpg

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sagaz_trigger_slots (
    key TEXT NOT NULL,
    holder TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (key, holder)
);
CREATE TABLE IF NOT EXISTS sagaz_trigger_rates (
    key TEXT PRIMARY KEY,
    next_at DOUBLE PRECISION NOT NULL
);
"""

_ACQUIRE = """
INSERT INTO sagaz_trigger_slots (key, holder, expires_at)
VALUES ($1, $2, now() + make_interval(secs => $3))
ON CONFLICT (key, holder) DO UPDATE SET expires_at = EXCLUDED.expires_at
"""

# The reserved start is the later of now and the previous reservation's end; an insert
# starts now. A start more than $3 seconds away is not reserved: no row comes back.
_RESERVE = """
INSERT INTO sagaz_trigger_rates AS r (key, next_at)
VALUES ($1, extract(epoch FROM now()) + $2)
ON CONFLICT (key) DO UPDATE
    SET next_at = GREATEST(r.next_at, extract(epoch FROM now())) + $2
    WHERE GREATEST(r.next_at, extract(epoch FROM now())) - extract(epoch FROM now()) <= $3
RETURNING next_at - $2 - extract(epoch FROM now()) AS wait
"""


class PostgreSQLTriggerSlots(TriggerSlots):
    if TYPE_CHECKING:

        async def _get_pool(self) -> asyncpg.Pool: ...

    async def _slots_pool(self) -> asyncpg.Pool:
        pool = await self._get_pool()
        state: dict[str, Any] = self.__dict__.setdefault("_slots_state", {})
        if not state.get("schema"):
            async with pool.acquire() as conn:
                await apply_schema(conn, "trigger_slots", _SCHEMA)
            state["schema"] = True
        return pool

    async def acquire_slot(self, key: str, limit: int, holder: str, lease_seconds: float) -> bool:
        pool = await self._slots_pool()
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('sagaz_trigger:' || $1))", key
            )
            await conn.execute(
                "DELETE FROM sagaz_trigger_slots WHERE key = $1 AND expires_at <= now()", key
            )
            held = {
                row["holder"]
                for row in await conn.fetch(
                    "SELECT holder FROM sagaz_trigger_slots WHERE key = $1", key
                )
            }
            if holder not in held and len(held) >= limit:
                return False
            await conn.execute(_ACQUIRE, key, holder, float(lease_seconds))
            return True

    async def renew_slot(self, key: str, holder: str, lease_seconds: float) -> None:
        pool = await self._slots_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE sagaz_trigger_slots SET expires_at = now() + make_interval(secs => $3) "
                "WHERE key = $1 AND holder = $2",
                key,
                holder,
                float(lease_seconds),
            )

    async def release_slot(self, key: str, holder: str) -> None:
        pool = await self._slots_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM sagaz_trigger_slots WHERE key = $1 AND holder = $2", key, holder
            )

    async def reserve_rate(self, key: str, interval: float, max_wait: float) -> float | None:
        pool = await self._slots_pool()
        async with pool.acquire() as conn:
            wait = await conn.fetchval(_RESERVE, key, float(interval), float(max_wait))
        return None if wait is None else max(float(wait), 0.0)
