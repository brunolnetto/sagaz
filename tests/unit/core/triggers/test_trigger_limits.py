"""``@trigger(max_concurrent=, rate_limit=)`` hold, across processes, through the storage
(#972, #976)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import AsyncExitStack
from uuid import uuid4

import pytest

from sagaz import Saga, SagaConfig, action, configure
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.backends.memory import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots
from sagaz.core.triggers import _limits, fire_event, trigger
from sagaz.core.triggers.decorators import TriggerMetadata
from sagaz.core.triggers.registry import TriggerRegistry

PG_URL = os.environ.get("SAGAZ_TEST_POSTGRES_URL")
REDIS_URL = os.environ.get("SAGAZ_TEST_REDIS_URL")


@pytest.fixture(autouse=True)
def clean_registry():
    TriggerRegistry.clear()
    yield
    TriggerRegistry.clear()


# ---------------------------------------------------------------------------
# The storage operations: two instances stand for two processes on one store.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["memory", "sqlite", "postgresql", "redis"])
async def two_stores(request, tmp_path):
    """Two storage objects on one store, as two processes would hold."""
    async with AsyncExitStack() as stack:
        if request.param == "memory":
            one = InMemorySagaStorage()
            yield one, one  # one process: the same object
            return
        if request.param == "sqlite":
            path = str(tmp_path / "sagas.db")
            stores = [SQLiteSagaStorage(path), SQLiteSagaStorage(path)]
        elif request.param == "postgresql":
            if not PG_URL:
                pytest.skip("no PostgreSQL")
            from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

            stores = [PostgreSQLSagaStorage(PG_URL), PostgreSQLSagaStorage(PG_URL)]
        else:
            if not REDIS_URL:
                pytest.skip("no Redis")
            from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

            stores = [RedisSagaStorage(REDIS_URL), RedisSagaStorage(REDIS_URL)]
        for store in stores:
            await stack.enter_async_context(store)
        yield stores[0], stores[1]


async def test_concurrent_takers_get_exactly_the_limit(two_stores):
    one, two = two_stores
    key = f"k-{uuid4().hex}"
    results = await asyncio.gather(
        *((one if n % 2 else two).acquire_slot(key, 3, f"h{n}", 30) for n in range(12))
    )
    assert sum(results) == 3


async def test_a_released_or_expired_slot_is_free_again(two_stores):
    one, two = two_stores
    key = f"k-{uuid4().hex}"
    assert await one.acquire_slot(key, 1, "a", 30)
    assert not await two.acquire_slot(key, 1, "b", 30)
    await one.release_slot(key, "a")
    assert await two.acquire_slot(key, 1, "b", 0.3)
    assert not await one.acquire_slot(key, 1, "c", 30)
    await asyncio.sleep(0.5)  # b's process died: its lease expires
    assert await one.acquire_slot(key, 1, "c", 30)


async def test_a_renewed_slot_stays_held(two_stores):
    one, two = two_stores
    key = f"k-{uuid4().hex}"
    assert await one.acquire_slot(key, 1, "a", 0.4)
    await asyncio.sleep(0.2)
    await one.renew_slot(key, "a", 30)
    await asyncio.sleep(0.4)
    assert not await two.acquire_slot(key, 1, "b", 30)


async def test_reservations_are_spaced_and_bounded(two_stores):
    one, two = two_stores
    key = f"k-{uuid4().hex}"
    # Each reservation measures its wait from its own clock reading, so the time the five
    # calls take shortens the later waits: the spacing (1 s) leaves room for a slow runner.
    waits = await asyncio.gather(
        *((one if n % 2 else two).reserve_rate(key, 1.0, 2.5) for n in range(5))
    )
    taken = sorted(w for w in waits if w is not None)
    assert len(taken) == 3  # 0, 1, 2; the next two would wait more than 2.5 s
    assert taken == pytest.approx([0.0, 1.0, 2.0], abs=0.4)


# ---------------------------------------------------------------------------
# The trigger engine.
# ---------------------------------------------------------------------------


def define(peak: dict[str, int], *, sleep: float = 0.2, fail: bool = False, **limits):
    class Order(Saga):
        saga_name = "order"

        @trigger(source="orders", **limits)
        def on_order(self, event):
            return dict(event)

        @action("reserve", max_retries=0)
        async def reserve(self, ctx):
            peak["running"] += 1
            peak["max"] = max(peak["max"], peak["running"])
            peak["starts"].append(time.monotonic())
            try:
                await asyncio.sleep(sleep)
                if fail:
                    msg = "down"
                    raise ConnectionError(msg)
            finally:
                peak["running"] -= 1

    return Order


def counters() -> dict:
    return {"running": 0, "max": 0, "starts": []}


async def settle(peak: dict, expected: int, timeout: float = 5) -> None:
    """Wait for *expected* starts, and for every saga the engine runs to end."""
    from sagaz.core.triggers.engine import _engine

    async with asyncio.timeout(timeout):
        while len(peak["starts"]) < expected or _engine._background_tasks:
            await asyncio.sleep(0.01)


async def test_events_fired_together_do_not_pass_max_concurrent():
    """The reproduction of #976: ten events at once ran ten sagas with max_concurrent=1."""
    configure(SagaConfig(storage=InMemorySagaStorage()))
    peak = counters()
    define(peak, max_concurrent=1)
    started = await asyncio.gather(*(fire_event("orders", {"order_id": n}) for n in range(10)))
    await settle(peak, 1)
    assert peak["max"] == 1
    assert sum(len(ids) for ids in started) == 1  # the others were skipped, not queued


async def test_a_slot_is_given_back_however_the_saga_ends():
    configure(SagaConfig(storage=InMemorySagaStorage()))
    peak = counters()
    define(peak, max_concurrent=1, sleep=0.01, fail=True)
    for n in range(3):
        assert await fire_event("orders", {"order_id": n})
        await settle(peak, n + 1)
    assert len(peak["starts"]) == 3


async def test_rate_limit_spaces_the_starts():
    configure(SagaConfig(storage=InMemorySagaStorage()))
    peak = counters()
    define(peak, rate_limit=10, sleep=0)
    await asyncio.gather(*(fire_event("orders", {"order_id": n}) for n in range(4)))
    await settle(peak, 4)
    gaps = [b - a for a, b in zip(peak["starts"], peak["starts"][1:], strict=False)]
    assert all(gap >= 0.08 for gap in gaps), gaps  # 10 per second, with timer slack


async def test_events_past_the_bound_are_refused(caplog):
    configure(SagaConfig(storage=InMemorySagaStorage()))
    peak = counters()
    define(peak, rate_limit=2, rate_limit_max_wait=0.6, sleep=0)
    with caplog.at_level(logging.WARNING):
        started = await asyncio.gather(*(fire_event("orders", {"order_id": n}) for n in range(4)))
    assert sum(len(ids) for ids in started) == 2  # now and 0.5 s; 1 s is past 0.6 s
    assert "it is refused" in caplog.text


async def test_an_event_whose_saga_exists_uses_no_slot():
    storage = InMemorySagaStorage()
    configure(SagaConfig(storage=storage))
    peak = counters()

    class Order(Saga):
        saga_name = "order"

        @trigger(source="orders", max_concurrent=1, idempotency_key="order_id")
        def on_order(self, event):
            return dict(event)

        @action("reserve")
        async def reserve(self, ctx):
            peak["starts"].append(time.monotonic())
            await asyncio.sleep(0.3)

    first = await fire_event("orders", {"order_id": 1})
    await asyncio.sleep(0.05)
    again = await fire_event("orders", {"order_id": 1})  # exists: returned, not limited
    assert again == first


class _Broken(InMemorySagaStorage):
    async def acquire_slot(self, *args, **kwargs):
        msg = "storage down"
        raise ConnectionError(msg)

    async def reserve_rate(self, *args, **kwargs):
        msg = "storage down"
        raise ConnectionError(msg)


@pytest.mark.parametrize("limits", [{"max_concurrent": 5}, {"rate_limit": 100}])
async def test_a_failing_storage_holds_the_events(limits, caplog):
    configure(SagaConfig(storage=_Broken()))
    peak = counters()
    define(peak, sleep=0, **limits)
    with caplog.at_level(logging.ERROR):
        assert await fire_event("orders", {"order_id": 1}) == []
    await asyncio.sleep(0.05)
    assert peak["starts"] == []
    assert "the event is held" in caplog.text


class _Unsupported(InMemorySagaStorage):
    """A storage that does not share limits (the interface's default)."""

    acquire_slot = TriggerSlots.acquire_slot
    renew_slot = TriggerSlots.renew_slot
    release_slot = TriggerSlots.release_slot
    reserve_rate = TriggerSlots.reserve_rate


async def test_a_storage_without_the_operations_limits_each_process(caplog, monkeypatch):
    monkeypatch.setattr(_limits, "_warned", set())
    configure(SagaConfig(storage=_Unsupported()))
    peak = counters()
    define(peak, max_concurrent=1)
    with caplog.at_level(logging.WARNING):
        await asyncio.gather(*(fire_event("orders", {"order_id": n}) for n in range(5)))
    await settle(peak, 1)
    assert peak["max"] == 1
    assert "applies rate_limit and max_concurrent on its own" in caplog.text


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        ({"max_concurrent": 0}, "max_concurrent"),
        ({"max_concurrent": -1}, "max_concurrent"),
        ({"max_concurrent": 1.5}, "max_concurrent"),
        ({"rate_limit": 0}, "rate_limit"),
        ({"rate_limit": -2}, "rate_limit"),
        ({"rate_limit": 1, "rate_limit_max_wait": -1}, "rate_limit_max_wait"),
    ],
)
def test_a_limit_that_cannot_be_right_is_refused(limits, message):
    with pytest.raises(SagaDefinitionError, match=message):
        TriggerMetadata(source="orders", config={}, **limits)
