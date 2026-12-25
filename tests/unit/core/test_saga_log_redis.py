"""What only the Redis saga log does: retries on a conflicting client, and its own client.

The contract itself runs on Redis with the other stores (``test_saga_log.py``).
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import fakeredis
import pytest
from redis.exceptions import WatchError

from sagaz.core.storage.saga_log import Deadline, LogWrite
from sagaz.core.storage.saga_log import _redis_write as w
from sagaz.core.storage.saga_log.redis import RedisSagaLogStore
from sagaz.core.tenant import system_scope, tenant_scope
from tests.unit.core.test_saga_log import T0, event, tx


def deadline_for(owner: str = "orders") -> Deadline:
    return Deadline("t-1", owner, T0)


@pytest.fixture
async def store():
    log = RedisSagaLogStore(client=fakeredis.FakeAsyncRedis())
    yield log
    await log.close()


def conflicting(times: int):
    """A ``read_state`` that loses to another client *times* times first."""
    real = w.read_state
    lost = []

    async def read(*args):
        if len(lost) < times:
            lost.append(1)
            raise WatchError
        return await real(*args)

    return read


class TestConflicts:
    async def test_a_write_that_lost_a_race_is_tried_again(self, store):
        with patch.object(w, "read_state", conflicting(2)):
            (stored,) = await store.write(LogWrite(transaction=tx(), events=[event()]))
        assert stored.sequence == 1
        assert [e.event_id for e in await store.events("t-1")] == [stored.event_id]

    async def test_a_write_that_always_loses_gives_up(self, store):
        with (
            patch.object(w, "read_state", conflicting(w.MAX_ATTEMPTS)),
            pytest.raises(RuntimeError, match="kept conflicting"),
        ):
            await store.write(LogWrite(events=[event()]))
        assert await store.events("t-1") == []

    async def test_a_claim_that_lost_a_race_is_tried_again(self, store):
        await store.write(LogWrite(transaction=tx(), deadline=deadline_for()))
        client = store._redis
        pipeline = client.pipeline
        lost = []

        def racing(*args, **kwargs):
            pipe = pipeline(*args, **kwargs)
            get = pipe.get

            async def get_then_lose(key):
                if not lost:  # another replica changed the key since WATCH
                    lost.append(key)
                    raise WatchError
                return await get(key)

            pipe.get = get_then_lose
            return pipe

        with patch.object(client, "pipeline", racing):
            assert await store.claim_deadline("orders", "t-1", T0, timedelta(seconds=30))
        assert lost


class TestTornReads:
    """The checks read keys one at a time: a write that commits between two of them is a
    race lost, tried again, not a refusal (#630: two trackers recording one event)."""

    async def test_a_duplicate_seen_after_a_stale_row_is_a_lost_race(self):
        from sagaz.core.storage.saga_log import ConcurrencyError, StatusChange

        server = fakeredis.FakeServer()
        store = RedisSagaLogStore(client=fakeredis.FakeAsyncRedis(server=server))
        other = RedisSagaLogStore(client=fakeredis.FakeAsyncRedis(server=server))
        first = event(event_id="e-1")

        def batch() -> LogWrite:
            keep = StatusChange("t-1", "executing", 1)
            return LogWrite(transaction=tx(), status=keep, events=[first])

        real = w.read_state
        raced = []

        async def read_then_lose(*args):
            state = await real(*args)  # no row yet
            if not raced:  # the other writer commits the row and the event now
                raced.append(1)
                await other.write(batch())
            return state

        try:
            with (
                patch.object(w, "read_state", read_then_lose),
                pytest.raises(ConcurrencyError),
            ):
                await store.write(batch())
            assert [e.event_id for e in await store.events("t-1")] == ["e-1"]
        finally:
            await store.close()
            await other.close()


class TestReads:
    async def test_a_duplicate_of_a_stored_event_id_is_refused(self, store):
        await store.write(LogWrite(events=[event(event_id="e-1")]))
        with pytest.raises(ValueError, match="Duplicate event_id"):
            await store.write(LogWrite(events=[event(event_id="e-1")]))

    async def test_a_tenant_lists_only_its_transactions(self, store):
        with tenant_scope("acme"):
            await store.write(LogWrite(transaction=tx("t-a")))
        with tenant_scope("globex"):
            await store.write(LogWrite(transaction=tx("t-g")))
            assert [t.transaction_id for t in await store.list_transactions()] == ["t-g"]
        with system_scope():
            assert len(await store.list_transactions()) == 2

    async def test_due_deadlines_of_other_owners_stay_unclaimed(self, store):
        await store.write(LogWrite(transaction=tx(), deadline=deadline_for(owner="billing")))
        later = T0 + timedelta(days=1)
        assert await store.claim_due_deadlines(["orders"], later, timedelta(seconds=30)) == []
        assert await store.claim_due_deadlines(["billing"], later, timedelta(seconds=30))


class TestOwnClient:
    async def test_a_url_store_connects_on_first_use_and_closes(self):
        server = fakeredis.FakeServer()
        made = []

        def connect(url, **kwargs):
            client = fakeredis.FakeAsyncRedis(server=server)
            made.append((url, client))
            return client

        with patch("redis.asyncio.from_url", connect):
            store = RedisSagaLogStore("redis://cache:6379/2")
            await store.write(LogWrite(transaction=tx()))
            assert await store.get_transaction("t-1") is not None
            assert await store.outbox_storage().get_by_id("missing") is None
            await store.close()
        assert made[0][0] == "redis://cache:6379/2"
        assert store._redis is None
