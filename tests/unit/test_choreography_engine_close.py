"""The engine closes the saga log it built from a URL when it stops (#767)."""

from __future__ import annotations

import logging
import subprocess
import sys
import textwrap

from sagaz.choreography import ChoreographyEngine, Event, EventBus
from sagaz.core.storage.saga_log import create_saga_log_store
from tests.unit._blueprint import blueprint
from tests.unit._log_state import sqlite_log_state
from tests.unit.test_choreography_compensation import Inventory

SHIPPED = "order.shipped"
#: Inventory alone; the rest of the shop publishes the completion.
SHOP = blueprint([Inventory()], SHIPPED)


async def run_to_completed(engine: ChoreographyEngine, bus: EventBus) -> Inventory:
    inventory = Inventory()
    engine.register(inventory)
    await engine.start()
    await bus.publish(Event("order.created", {"order_id": "o-1"}, saga_id="t-1"))
    await bus.publish(Event(SHIPPED, saga_id="t-1"))
    return inventory


class TestCallerOwned:
    async def test_stop_leaves_a_state_object_open(self, tmp_path):
        state = sqlite_log_state(str(tmp_path / "log.db"))
        bus = EventBus()
        engine = ChoreographyEngine(bus, choreography=SHOP, state=state)
        await run_to_completed(engine, bus)
        await engine.relay.relay()
        await engine.stop()
        await engine.stop()
        try:
            assert state.log._conn is not None
            assert state.log._conn._running
            assert await state.ended("inventory", "t-1") == "completed"
        finally:
            await state.close()

    async def test_stop_leaves_a_saga_log_object_open(self, tmp_path):
        log = create_saga_log_store(f"sqlite://{tmp_path / 'log.db'}")
        bus = EventBus()
        engine = ChoreographyEngine(bus, saga_log=log)
        await run_to_completed(engine, bus)
        await engine.stop()
        try:
            assert log._conn is not None
            assert log._conn._running
        finally:
            await log.close()


class TestSagaLogURL:
    async def test_stop_closes_a_saga_log_built_from_a_url(self, tmp_path):
        bus = EventBus()
        engine = ChoreographyEngine(bus, saga_log=f"sqlite://{tmp_path / 'log.db'}")
        await run_to_completed(engine, bus)
        log = engine._state.log
        conn = log._conn
        assert conn is not None
        assert conn._running
        await engine.stop()
        await engine.stop()
        assert log._conn is None
        assert not conn._running


SCRIPT = textwrap.dedent(
    """
    import asyncio, sys
    from sagaz.choreography import ChoreographyEngine, Event, EventBus
    from tests.unit.test_choreography_engine_close import SHOP
    from tests.unit.test_choreography_compensation import Inventory

    async def main():
        bus = EventBus()
        engine = ChoreographyEngine(bus, saga_log="sqlite://" + sys.argv[1], choreography=SHOP)
        engine.register(Inventory())
        await engine.start()
        await bus.publish(Event("order.created", {"order_id": "o-1"}, saga_id="t-1"))
        await bus.publish(Event("order.shipped", saga_id="t-1"))
        await engine.stop()

    asyncio.run(main())
    """
)


def test_the_process_exits_after_stop(tmp_path):
    """Before #767 the open aiosqlite connection kept the interpreter alive."""
    done = subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", SCRIPT, str(tmp_path / "s.db")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
