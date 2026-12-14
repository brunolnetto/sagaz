"""The engine closes the state and saga log it built from a URL when it stops (#767)."""

from __future__ import annotations

import logging
import subprocess
import sys
import textwrap

from sagaz.choreography import ChoreographyEngine, Event, EventBus
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.storage.saga_log import create_saga_log_store
from tests.unit.test_choreography_compensation import Inventory

SHIPPED = "order.shipped"


async def run_to_completed(engine: ChoreographyEngine, bus: EventBus) -> Inventory:
    inventory = Inventory()
    engine.register(inventory)
    await engine.start()
    await bus.publish(Event("order.created", {"order_id": "o-1"}, saga_id="t-1"))
    await bus.publish(Event(SHIPPED, saga_id="t-1"))
    return inventory


class TestStateURL:
    async def test_stop_closes_a_state_built_from_a_url(self, tmp_path):
        bus = EventBus()
        engine = ChoreographyEngine(
            bus, state=f"sqlite://{tmp_path / 's.db'}", completion_events=[SHIPPED]
        )
        inventory = await run_to_completed(engine, bus)
        state = engine._state
        assert isinstance(state, SQLiteParticipantState)
        assert await state.ended("inventory", "t-1") == "completed"
        conn = state._conn
        assert conn is not None
        assert conn._running
        assert inventory.reserved == ["o-1"]

        await engine.stop()

        assert state._conn is None
        assert not conn._running
        # aiosqlite's close() queues the stop and returns: the worker thread may still be
        # finishing, so wait for it (bounded) rather than check it at once (#848).
        conn._thread.join(timeout=5)
        assert not conn._thread.is_alive()

    async def test_stop_twice_is_safe(self, tmp_path):
        bus = EventBus()
        engine = ChoreographyEngine(
            bus, state=f"sqlite://{tmp_path / 's.db'}", completion_events=[SHIPPED]
        )
        await run_to_completed(engine, bus)
        await engine.stop()
        await engine.stop()
        assert not engine.is_running
        assert engine._state._conn is None

    async def test_a_restarted_engine_reopens_its_state(self, tmp_path):
        bus = EventBus()
        engine = ChoreographyEngine(
            bus, state=f"sqlite://{tmp_path / 's.db'}", completion_events=[SHIPPED]
        )
        await run_to_completed(engine, bus)
        await engine.stop()
        await engine.start()
        assert await engine._state.ended("inventory", "t-1") == "completed"
        await engine.stop()
        assert engine._state._conn is None

    async def test_a_failing_close_is_logged_and_does_not_raise(self, tmp_path, caplog):
        engine = ChoreographyEngine(EventBus(), state=f"sqlite://{tmp_path / 's.db'}")

        async def broken() -> None:
            msg = "disk gone"
            raise OSError(msg)

        engine._state.close = broken
        with caplog.at_level(logging.ERROR, logger="sagaz.choreography"):
            await engine.stop()
        assert "Could not close" in caplog.text


class TestCallerOwned:
    async def test_stop_leaves_a_state_object_open(self, tmp_path):
        state = SQLiteParticipantState(str(tmp_path / "s.db"))
        bus = EventBus()
        engine = ChoreographyEngine(bus, state=state, completion_events=[SHIPPED])
        await run_to_completed(engine, bus)
        conn = state._conn
        await engine.stop()
        await engine.stop()
        try:
            assert state._conn is conn
            assert conn is not None
            assert conn._running
            assert await state.ended("inventory", "t-1") == "completed"
        finally:
            await state.close()

    async def test_stop_leaves_a_saga_log_object_open(self, tmp_path):
        log = create_saga_log_store(f"sqlite://{tmp_path / 'log.db'}")
        bus = EventBus()
        engine = ChoreographyEngine(bus, saga_log=log, completion_events=[SHIPPED])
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
        engine = ChoreographyEngine(
            bus, saga_log=f"sqlite://{tmp_path / 'log.db'}", completion_events=[SHIPPED]
        )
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
    from tests.unit.test_choreography_compensation import Inventory

    async def main():
        bus = EventBus()
        engine = ChoreographyEngine(
            bus, state="sqlite://" + sys.argv[1], completion_events=["order.shipped"]
        )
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
