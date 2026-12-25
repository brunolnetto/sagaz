"""``choreography_lifespan``: a choreography service's engine runs for the life of its app."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    on_event,
)
from sagaz.integrations.fastapi import choreography_lifespan


class Calls:
    def __init__(self) -> None:
        self.log: list[str] = []

    def part(self, name: str, fails: bool = False) -> object:
        calls = self

        class Part:
            async def start(self) -> None:
                if fails:
                    msg = f"{name} cannot start"
                    raise RuntimeError(msg)
                calls.log.append(f"start {name}")

            async def stop(self) -> None:
                calls.log.append(f"stop {name}")

        return Part()


async def test_it_starts_bus_tracker_engine_and_stops_them_in_reverse():
    calls = Calls()
    lifespan = choreography_lifespan(
        calls.part("engine"), bus=calls.part("bus"), tracker=calls.part("tracker")
    )
    async with lifespan(None):
        assert calls.log == ["start bus", "start tracker", "start engine"]
    assert calls.log[3:] == ["stop engine", "stop tracker", "stop bus"]


async def test_what_started_is_stopped_when_a_later_part_fails_to_start():
    calls = Calls()
    lifespan = choreography_lifespan(calls.part("engine", fails=True), bus=calls.part("bus"))
    with pytest.raises(RuntimeError, match="engine cannot start"):
        async with lifespan(None):
            pass
    assert calls.log == ["start bus", "stop bus"]


async def test_a_bus_not_passed_is_left_alone():
    calls = Calls()
    async with choreography_lifespan(calls.part("engine"))(None):
        pass
    assert calls.log == ["start engine", "stop engine"]


def test_it_needs_an_engine_or_a_tracker():
    with pytest.raises(ValueError, match="needs an engine"):
        choreography_lifespan()


class Inventory(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="inventory")
        self.reserved: list[str] = []

    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        self.reserved.append(event.saga_id or "")


def test_a_fastapi_app_handles_events_while_it_runs():
    bus = EventBus()
    engine = ChoreographyEngine(bus, saga_log="memory://")
    inventory = Inventory()
    engine.register(inventory)
    tracker = ChoreographyTracker(bus)
    app = FastAPI(lifespan=choreography_lifespan(engine, tracker=tracker))

    @app.post("/orders/{order_id}")
    async def create(order_id: str) -> dict[str, str]:
        await bus.publish(Event("order.created", {}, saga_id=order_id))
        return {"order": order_id}

    with TestClient(app) as client:
        assert engine.is_running
        assert client.post("/orders/o-1").json() == {"order": "o-1"}
        assert inventory.reserved == ["o-1"]
    assert not engine.is_running
