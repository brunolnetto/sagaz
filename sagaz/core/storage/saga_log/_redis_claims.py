"""Deadlines, delivery reservations and activity claims of the Redis saga log.

Each operation that reads before it writes watches the key it reads and retries when
another client changed it, so two replicas never both claim one deadline or delivery.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log import _redis_keys as rk
from sagaz.core.storage.saga_log._model import Activity, Deadline
from sagaz.core.storage.saga_log._suspension import resumed_deadline

T = TypeVar("T")
CONSUMED = b"consumed"  # a delivery handled for good; else the ISO end of its reservation


def _now() -> float:
    return datetime.now(UTC).timestamp()


def _held(deadline: Deadline, now: datetime) -> bool:
    """Not claimable at *now*: claimed, or suspended for forward recovery (#665)."""
    taken = deadline.claimed_until is not None and deadline.claimed_until > now
    return taken or deadline.suspended_at is not None


class RedisClaimsMixin:
    # Provided by the store.
    _keys: rk.Keys
    _client: Callable[[], Awaitable[rk.Client]]

    async def _watching(self, key: str, step: Callable[[rk.Pipe, bytes | None], Awaitable[T]]) -> T:
        """Run *step* (pipe, current value) under ``WATCH key``, again if *key* changed."""
        from redis.exceptions import WatchError

        client = await self._client()
        while True:
            async with client.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key)
                    return await step(pipe, await pipe.get(key))
                except WatchError:
                    continue

    # -- deadlines -----------------------------------------------------------------

    async def _update_deadline(
        self, key: str, change: Callable[[Deadline], Deadline | None]
    ) -> Deadline | None:
        """Store ``change(deadline)`` unless it is ``None``; return what was stored."""

        async def step(pipe: rk.Pipe, raw: bytes | None) -> Deadline | None:
            if raw is None:
                return None
            new = change(codec.to_deadline(rk.load(raw)))
            if new is None:
                return None
            pipe.multi()
            pipe.set(key, rk.dump_deadline(new, new.tenant_id or ""))
            pipe.zadd(self._keys.deadlines_due, {key: new.due_at.timestamp()})
            await pipe.execute()
            return new

        return await self._watching(key, step)

    async def claim_due_deadlines(
        self, owners: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        client = await self._client()
        names = set(owners)
        due = await client.zrangebyscore(self._keys.deadlines_due, "-inf", now.timestamp())
        found: list[Deadline] = []
        for member in due:
            if len(found) == limit:
                break
            key = rk.text(member) or ""
            if key.rsplit(rk.SEP, 1)[-1] not in names:
                continue
            original: list[Deadline] = []

            def take(d: Deadline, kept: list[Deadline] = original) -> Deadline | None:
                if d.due_at > now or _held(d, now):
                    return None
                kept.append(d)
                return replace(d, claimed_until=now + lease)

            if await self._update_deadline(key, take) is not None:
                found.append(original[-1])
        return found

    async def deadline(self, owner: str, transaction_id: str) -> Deadline | None:
        client = await self._client()
        raw = await client.get(self._keys.deadline(write_tenant(), transaction_id, owner))
        return None if raw is None else codec.to_deadline(rk.load(raw))

    async def claim_deadline(
        self, owner: str, transaction_id: str, now: datetime, lease: timedelta
    ) -> bool:
        key = self._keys.deadline(write_tenant(), transaction_id, owner)
        stored = await self._update_deadline(
            key, lambda d: None if _held(d, now) else replace(d, claimed_until=now + lease)
        )
        return stored is not None

    async def suspend_deadline(self, owner: str, transaction_id: str, at: datetime) -> bool:
        key = self._keys.deadline(write_tenant(), transaction_id, owner)
        stored = await self._update_deadline(
            key, lambda d: None if d.suspended_at is not None else replace(d, suspended_at=at)
        )
        return stored is not None

    async def resume_deadline(
        self, owner: str, transaction_id: str, at: datetime
    ) -> Deadline | None:
        key = self._keys.deadline(write_tenant(), transaction_id, owner)
        return await self._update_deadline(
            key, lambda d: None if d.suspended_at is None else resumed_deadline(d, at)
        )

    # -- deliveries ----------------------------------------------------------------

    async def claim_delivery(self, participant: str, event_id: str) -> bool:
        client = await self._client()
        tenant = write_tenant()
        key = self._keys.delivery(tenant, participant, event_id)
        if not await client.set(key, CONSUMED, nx=True):
            return False
        await client.zadd(self._keys.consumed(tenant, participant), {event_id: _now()})
        return True

    async def lease_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        key = self._keys.delivery(write_tenant(), participant, event_id)
        now = datetime.now(UTC)

        async def step(pipe: rk.Pipe, raw: bytes | None) -> bool:
            if raw == CONSUMED:
                return False
            until = None if raw is None else codec.as_datetime(rk.text(raw))
            if until is not None and until > now:
                return False
            pipe.multi()
            pipe.set(key, (now + lease).isoformat())
            await pipe.execute()
            return True

        return await self._watching(key, step)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        client = await self._client()
        tenant = write_tenant()
        async with client.pipeline(transaction=True) as pipe:
            pipe.set(self._keys.delivery(tenant, participant, event_id), CONSUMED)
            pipe.zadd(self._keys.consumed(tenant, participant), {event_id: _now()})
            await pipe.execute()

    async def release_delivery(self, participant: str, event_id: str) -> None:
        key = self._keys.delivery(write_tenant(), participant, event_id)

        async def step(pipe: rk.Pipe, raw: bytes | None) -> None:
            if raw is None or raw == CONSUMED:
                return
            pipe.multi()
            pipe.delete(key)
            await pipe.execute()

        await self._watching(key, step)

    async def delete_deliveries(
        self, participant: str | None, before: datetime, *, keep_prefix: str | None = None
    ) -> int:
        client = await self._client()
        tenant = write_tenant()
        if participant is not None:
            return await self._delete_old(tenant, participant, before, keep_prefix)
        deleted = 0
        async for raw in client.scan_iter(match=self._keys.consumed_glob(tenant)):
            name = (rk.text(raw) or "").split(rk.SEP, 1)[1]
            deleted += await self._delete_old(tenant, name, before, keep_prefix)
        return deleted

    async def _delete_old(
        self, tenant: str, participant: str, before: datetime, keep_prefix: str | None
    ) -> int:
        client = await self._client()
        index = self._keys.consumed(tenant, participant)
        found = await client.zrangebyscore(index, "-inf", f"({before.timestamp()}")
        old = [rk.text(raw) or "" for raw in found]
        if keep_prefix is not None:
            old = [e for e in old if not e.startswith(keep_prefix)]
        if not old:
            return 0
        async with client.pipeline(transaction=True) as pipe:
            pipe.delete(*(self._keys.delivery(tenant, participant, e) for e in old))
            pipe.zrem(index, *old)
            await pipe.execute()
        return len(old)

    # -- activities ----------------------------------------------------------------

    async def claim_activity(self, activity: Activity) -> Activity:
        client = await self._client()
        tenant = write_tenant()
        key = self._keys.activities(tenant, activity.transaction_id)
        async with client.pipeline(transaction=True) as pipe:
            pipe.hsetnx(key, activity.activity_id, rk.dump_activity(activity, tenant))
            pipe.sadd(self._keys.tenants_of(activity.transaction_id), tenant)
            pipe.hget(key, activity.activity_id)
            *_, raw = await pipe.execute()
        return codec.to_activity(rk.load(raw))
