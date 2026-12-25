"""The Redis saga log (ADR-041; 3.0 cutover decision of 2026-12-23).

The same contract as the PostgreSQL and SQLite stores: a write stores its transaction,
status change, events, activities, deadlines and outbox messages all at once or not at
all (``WATCH``/``MULTI``, retried when another client got there first), and the version
check, claims, guards and duplicate event ids behave as they do there. Every key shares
one hash tag, so this works on a cluster as on one server. Durability is what the server
is configured for: run it with AOF (``appendfsync everysec`` or ``always``).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from sagaz.core.storage._tenancy import scoped_tenant, write_tenant
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log import _redis_keys as rk
from sagaz.core.storage.saga_log import _redis_write as w
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._model import (
    Activity,
    ConcurrencyError,
    ExportBatch,
    ExportedEvent,
    LogEvent,
    LogWrite,
    Participant,
    Snapshot,
    SnapshotKind,
    Transaction,
)
from sagaz.core.storage.saga_log._redis_claims import RedisClaimsMixin

if TYPE_CHECKING:
    from sagaz.core.storage.backends.redis.outbox import RedisOutboxStorage
    from sagaz.core.storage.interfaces import OutboxStorage


def _matching(t: Transaction, *wanted: str | None) -> tuple[str | None, ...]:
    """*wanted*, where each filter left out (``None``) stays ``None`` and the rest are *t*'s."""
    actual = (t.flow, str(t.coordination), t.status)
    return tuple(
        None if want is None else value for want, value in zip(wanted, actual, strict=True)
    )


async def _unchanged(pipe: rk.Pipe) -> None:
    """Raise ``WatchError`` if a key the write watched changed since it was read.

    The checks read keys one at a time: a concurrent writer can commit between two
    reads (the row read before it, its event id after it), so a refusal may come from
    a view that never existed. An empty ``MULTI``/``EXEC`` fails if a watched key
    changed: the write is then tried again on a fresh read, as one that lost a race.
    """
    pipe.multi()
    await pipe.execute()


class RedisSagaLogStore(RedisClaimsMixin, SagaLogStore):
    """A saga log on Redis.

    Args:
        url: ``redis://`` or ``rediss://`` URL of the server.
        prefix: The hash tag of every key (``{sagaz:log}:...``).
        client: An existing ``redis.asyncio`` client to use instead of connecting to *url*.
    """

    def __init__(
        self,
        url: str = "redis://localhost:6379",
        prefix: str = "sagaz:log",
        *,
        client: rk.Client | None = None,
    ) -> None:
        self.url = url
        self._keys = rk.Keys(prefix)
        self._redis: rk.Client | None = client
        self._owns_client = client is None
        self._init_lock = asyncio.Lock()
        self._outbox: RedisOutboxStorage | None = None

    async def _client(self) -> rk.Client:
        if self._redis is None:
            async with self._init_lock:
                if self._redis is None:
                    import redis.asyncio as redis

                    self._redis = redis.from_url(self.url)
        return self._redis

    def outbox_storage(self) -> OutboxStorage:
        """The outbox this log writes its messages to, in the same ``MULTI`` (ADR-041)."""
        return self._outbox_storage()

    def _outbox_storage(self) -> RedisOutboxStorage:
        if self._outbox is None:
            from sagaz.core.storage.backends.redis.outbox import RedisOutboxStorage

            self._outbox = RedisOutboxStorage(self.url, prefix=self._keys.outbox_prefix)
            if not self._owns_client:  # share the injected client
                self._outbox._redis = self._redis
                self._outbox._initialized = True
        return self._outbox

    async def close(self) -> None:
        if self._outbox is not None and self._outbox._redis is not self._redis:
            await self._outbox.close()
        if self._redis is not None and self._owns_client:
            await self._redis.aclose()
            self._redis = None

    # -- writes ------------------------------------------------------------------

    async def write(self, batch: LogWrite) -> list[LogEvent]:
        from redis.exceptions import WatchError

        tenant = write_tenant()
        client = await self._client()
        outbox = self._outbox_storage()
        if batch.publish:
            from sagaz.core.tenant import tenant_scope

            with tenant_scope(tenant):
                await outbox.prepare_insert()
        for _ in range(w.MAX_ATTEMPTS):
            async with client.pipeline(transaction=True) as pipe:
                try:
                    return await self._write(pipe, tenant, batch, outbox)
                except WatchError:
                    continue
        msg = f"saga log write kept conflicting after {w.MAX_ATTEMPTS} attempts"
        raise RuntimeError(msg)

    async def _write(
        self, pipe: rk.Pipe, tenant: str, batch: LogWrite, outbox: RedisOutboxStorage
    ) -> list[LogEvent]:
        keys = self._keys
        names = w.watched(keys, tenant, batch)
        if names:  # a write that only clears deadlines reads nothing
            await pipe.watch(*names)
        state = await w.read_state(pipe, keys, tenant, batch)
        try:
            await w.check(pipe, keys, state, batch)
        except (ValueError, ConcurrencyError):
            await _unchanged(pipe)  # a refusal read from a torn view is tried again
            raise
        pipe.multi()
        w.queue_transaction(pipe, keys, tenant, state, batch)
        stored = w.queue_events(pipe, keys, tenant, state, batch)
        w.queue_activities(pipe, keys, tenant, state, batch)
        w.queue_deadlines(pipe, keys, tenant, batch)
        w.queue_tenants(pipe, keys, tenant, batch)
        w.queue_outbox(pipe, outbox, tenant, batch)
        await pipe.execute()
        return stored

    async def register_participant(self, participant: Participant) -> None:
        client = await self._client()
        tenant = write_tenant()
        field = f"{tenant}{rk.SEP}{participant.name}"
        await client.hset(self._keys.participants, field, rk.dump_participant(participant, tenant))

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        client = await self._client()
        tenant = write_tenant()
        key = self._keys.snapshots(tenant, snapshot.transaction_id, str(snapshot.kind))
        async with client.pipeline(transaction=True) as pipe:
            pipe.hset(key, str(snapshot.sequence), rk.dump_snapshot(snapshot, tenant))
            pipe.sadd(self._keys.tenants_of(snapshot.transaction_id), tenant)
            await pipe.execute()

    # -- reads -------------------------------------------------------------------

    async def _tenants(self, transaction_id: str) -> list[str]:
        """The tenants with records of *transaction_id* that the current scope sees."""
        client = await self._client()
        members = {
            rk.text(m) or "" for m in await client.smembers(self._keys.tenants_of(transaction_id))
        }
        scope = scoped_tenant()
        return sorted(members if scope is None else members & {scope})

    async def get_transaction(self, transaction_id: str) -> Transaction | None:
        client = await self._client()
        for tenant in await self._tenants(transaction_id):
            raw = await client.get(self._keys.transaction(tenant, transaction_id))
            if raw is not None:
                return codec.to_transaction(rk.load(raw))
        return None

    async def list_transactions(
        self,
        *,
        flow: str | None = None,
        coordination: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[Transaction]:
        client = await self._client()
        scope = scoped_tenant()
        found: list[Transaction] = []
        for member in await client.zrevrange(self._keys.transactions, 0, -1):
            tenant, tid = (rk.text(member) or "").split(rk.SEP, 1)
            if scope is not None and tenant != scope:
                continue
            raw = await client.get(self._keys.transaction(tenant, tid))
            t = None if raw is None else codec.to_transaction(rk.load(raw))
            if t is not None and (flow, coordination, status) == _matching(
                t, flow, coordination, status
            ):
                found.append(t)
        return sorted(found, key=lambda t: t.started_at, reverse=True)[:limit]

    async def activities(self, transaction_id: str) -> list[Activity]:
        client = await self._client()
        rows = []
        for tenant in await self._tenants(transaction_id):
            stored = await client.hgetall(self._keys.activities(tenant, transaction_id))
            rows += [codec.to_activity(rk.load(v)) for v in stored.values()]
        return rows

    async def events(self, transaction_id: str, after_sequence: int = 0) -> list[LogEvent]:
        client = await self._client()
        found = []
        for tenant in await self._tenants(transaction_id):
            rows = await client.lrange(
                self._keys.events(tenant, transaction_id), after_sequence, -1
            )
            found += [codec.to_event(rk.load(r)) for r in rows]
        return found

    async def latest_snapshot(
        self, transaction_id: str, kind: SnapshotKind = SnapshotKind.PROJECTION
    ) -> Snapshot | None:
        client = await self._client()
        candidates = []
        for tenant in await self._tenants(transaction_id):
            rows = await client.hgetall(self._keys.snapshots(tenant, transaction_id, str(kind)))
            candidates += [codec.to_snapshot(rk.load(v)) for v in rows.values()]
        return max(candidates, key=lambda s: s.sequence, default=None)

    async def participants(self) -> list[Participant]:
        client = await self._client()
        scope = scoped_tenant()
        rows = [
            codec.to_participant(rk.load(v))
            for v in (await client.hgetall(self._keys.participants)).values()
        ]
        return sorted((p for p in rows if scope in (None, p.tenant_id)), key=lambda p: p.name)

    # -- export ------------------------------------------------------------------

    async def read_committed(self, after: str | None = None, limit: int = 500) -> ExportBatch:
        client = await self._client()
        start = 0 if after is None else int(after)
        rows = []
        for raw in await client.lrange(self._keys.commits, start, start + limit - 1):
            event = codec.to_event(rk.load(raw))
            stored = await client.get(
                self._keys.transaction(event.tenant_id or "", event.transaction_id)
            )
            t = None if stored is None else codec.to_transaction(rk.load(stored))
            rows.append(
                ExportedEvent(
                    event, None if t is None else str(t.coordination), None if t is None else t.flow
                )
            )
        return ExportBatch(rows, str(start + len(rows)) if rows else after)

    async def load_cursor(self, name: str) -> str | None:
        client = await self._client()
        return rk.text(await client.hget(self._keys.cursors, name))

    async def save_cursor(self, name: str, position: str) -> None:
        client = await self._client()
        await client.hset(self._keys.cursors, name, position)
