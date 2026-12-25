"""Role scripts run as participants (#757): durable state, retries and a pivot.

The second prototype of ADR-044, as tests: a checkout whose inventory, payments, audit and
shipping services are written as ``RoleScript`` subclasses, on the in-memory bus. The same
scenarios run on PostgreSQL in ``tests/integration/test_choreography_role_scripts_postgresql.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from sagaz.choreography import (
    COMPENSATE,
    ChoreographedSaga,
    Choreographer,
    Choreography,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    Role,
    RoleScript,
    compensates,
    handles,
)
from tests.unit._blueprint import ending
from tests.unit._log_state import sqlite_log_state

COMPLETED = "order.shipped"

checkout = Choreography(
    "checkout",
    completion_events={COMPLETED},
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(
            handles={"stock.reserved": {"payment.captured"}}, pivots={"stock.reserved"}
        ),
        "audit": Role(handles={"stock.reserved": set()}),  # terminal: it publishes nothing
        "shipping": Role(
            handles={"payment.captured": {COMPLETED}}, compensates={"payment.captured"}
        ),
    },
)


class InventoryScript(RoleScript, role="inventory"):
    @handles("order.created")
    async def reserve(self, event: Event) -> dict: ...

    @compensates("order.created")
    async def release(self, event: Event) -> None: ...


class PaymentsScript(RoleScript, role="payments"):
    @handles("stock.reserved")
    async def charge(self, event: Event) -> dict: ...


class AuditScript(RoleScript, role="audit"):
    @handles("stock.reserved")
    async def record(self, event: Event) -> None: ...


class ShippingScript(RoleScript, role="shipping"):
    @handles("payment.captured")
    async def ship(self, event: Event) -> dict: ...

    @compensates("payment.captured")
    async def recall(self, event: Event) -> None: ...


checkout_choreographer = Choreographer(
    checkout, scripts=[InventoryScript, PaymentsScript, AuditScript, ShippingScript]
)


class Shop:
    """What the services did. *fails* maps an action to how many times it raises;
    *returns* overrides what an action returns (default: the event's payload)."""

    def __init__(
        self, fails: dict[str, int] | None = None, returns: dict[str, object] | None = None
    ) -> None:
        self.fails = dict(fails or {})
        self.returns = dict(returns or {})
        self.done: list[str] = []
        self.undone: list[str] = []

    async def act(self, name: str, event: Event) -> object:
        if self.fails.get(name, 0) > 0:
            self.fails[name] -= 1
            msg = f"{name} failed"
            raise RuntimeError(msg)
        self.done.append(name)
        return self.returns[name] if name in self.returns else dict(event.data)


class Service:
    """A service's side of a script: its own constructor, then the script's."""

    def __init__(self, shop: Shop, name: str | None = None) -> None:
        self.shop = shop
        super().__init__(name=name)  # the script's: Service comes first


class Inventory(Service, checkout_choreographer.script("inventory")):
    async def reserve(self, event):
        return await self.shop.act("reserve", event)

    async def release(self, event):
        self.shop.undone.append("reserve")


class Payments(Service, PaymentsScript):
    async def charge(self, event):
        return await self.shop.act("charge", event)


class Audit(Service, AuditScript):
    async def record(self, event):
        await self.shop.act("record", event)  # returns None: a terminal handler


class Shipping(Service, ShippingScript):
    async def ship(self, event):
        return await self.shop.act("ship", event)

    async def recall(self, event):
        self.shop.undone.append("ship")


def services(shop: Shop) -> list[ChoreographedSaga]:
    return [Inventory(shop), Audit(shop), Payments(shop), Shipping(shop)]  # audit runs first


class Run:
    """One transaction of the checkout, every service in one engine."""

    def __init__(self, shop: Shop, *, max_retries: int = 0, state: Any = None) -> None:
        self.shop = shop
        self.bus = EventBus()
        self.seen: list[Event] = []
        self.engine = ChoreographyEngine(
            self.bus,
            choreography=checkout,
            state=state,
            default_max_retries=max_retries,
            retry_backoff_base=0,
        )
        self.tracker = ChoreographyTracker(
            self.bus, choreography=ending(checkout.completion_events), stall_after=timedelta(0)
        )
        self.orders = ChoreographedSaga(name="orders")
        for participant in [self.orders, *services(shop)]:
            self.engine.register(participant)

    async def _see(self, event: Event) -> None:
        self.seen.append(event)

    async def go(self) -> str:
        self.bus.subscribe("*", self._see)
        await self.engine.start()
        await self.tracker.start()
        try:
            await self.orders.begin("order.created", {"order_id": "o-1"}, correlation_id="t-1")
            if self.engine.relay is not None:  # on the saga log, events go out through it
                await self.engine.relay.relay()
            status = await self.tracker.status("t-1")
        finally:
            await self.tracker.stop()
            await self.engine.stop()
        assert status is not None
        self.status = status
        return status.status

    def published(self, event_type: str) -> int:
        return sum(1 for e in self.seen if e.event_type == event_type)

    def compensation_reason(self) -> str:
        (asked,) = [e for e in self.seen if e.event_type == COMPENSATE]
        return str(asked.data["reason"])


@pytest.fixture(params=["memory", "log-sqlite"])
async def state(request, tmp_path):
    if request.param == "memory":
        yield None
    else:
        sqlite = sqlite_log_state(str(tmp_path / "state.db"))
        yield sqlite
        await sqlite.close()


class TestTheScriptIsAParticipant:
    def test_it_is_named_after_its_role_and_declares_what_the_role_does(self):
        payments = Payments(Shop())
        assert payments.name == "payments"
        assert payments.emits("stock.reserved") == frozenset({"payment.captured"})
        assert payments._pivots == {"stock.reserved"}
        assert Inventory(Shop())._compensators.keys() == {"order.created"}

    def test_a_service_may_name_it_otherwise(self):
        assert Payments(Shop(), name="billing").name == "billing"


class TestOnDurableState:
    async def test_the_transaction_completes_and_every_action_runs_once(self, state):
        shop = Shop()
        run = Run(shop, state=state)
        assert await run.go() == "completed"
        assert sorted(shop.done) == ["charge", "record", "reserve", "ship"]
        assert run.published("stock.reserved") == run.published("payment.captured") == 1

    async def test_a_retried_handler_emits_the_next_event_once(self, state):
        shop = Shop(fails={"charge": 1})
        run = Run(shop, max_retries=1, state=state)
        assert await run.go() == "completed"
        assert shop.done.count("charge") == 1
        assert run.published("payment.captured") == 1

    async def test_after_the_pivot_its_ancestors_are_kept(self, state):
        shop = Shop(fails={"ship": 1})
        run = Run(shop, state=state)
        assert await run.go() == "partially_committed"
        assert shop.undone == []  # reserve led to the pivot, charge is the pivot

    async def test_before_the_pivot_everything_is_undone(self, state):
        shop = Shop(fails={"charge": 1})
        run = Run(shop, state=state)
        assert await run.go() == "rolled_back"
        assert shop.undone == ["reserve"]

    async def test_new_objects_over_the_same_database_compensate_from_the_ledger(self, tmp_path):
        url = f"sqlite://{tmp_path / 'log.db'}"
        before = Shop()
        await one_process(url, Inventory(before), Event("order.created", {}, saga_id="t-1"))
        assert before.done == ["reserve"]

        after = Shop()  # a restarted service: a new engine, state and participant
        await one_process(url, Inventory(after), Event(COMPENSATE, saga_id="t-1"))
        assert after.undone == ["reserve"]


async def one_process(url: str, participant: ChoreographedSaga, event: Event) -> None:
    bus = EventBus()
    engine = ChoreographyEngine(bus, choreography=checkout, saga_log=url)  # closed by stop()
    engine.register(participant)
    await engine.start()
    await bus.publish(event)
    await engine.relay.relay()
    await engine.stop()


class TestAHandlerThatMustEmit:
    async def test_returning_none_is_a_handler_failure_and_rolls_back(self, state):
        shop = Shop(returns={"charge": None})
        run = Run(shop, state=state)
        assert await run.go() == "rolled_back"  # not stalled
        assert "ContractViolationError" in run.compensation_reason()
        assert "emitted none of ['payment.captured']" in run.compensation_reason()
        assert shop.undone == ["reserve"]

    async def test_it_is_retried_as_any_failure(self):
        shop = Shop(returns={"charge": None})
        run = Run(shop, max_retries=2)
        assert await run.go() == "rolled_back"
        assert shop.done.count("charge") == 3

    async def test_a_terminal_handler_returning_none_completes(self, state):
        shop = Shop()
        assert await Run(shop, state=state).go() == "completed"
        assert "record" in shop.done

    async def test_a_payload_that_is_not_a_mapping_is_refused(self):
        run = Run(Shop(returns={"charge": "ok"}))
        assert await run.go() == "rolled_back"
        assert "returned a payload of type str, not a mapping" in run.compensation_reason()


SCRIPT = textwrap.dedent(
    """
    import asyncio, sys

    from sagaz.choreography import ChoreographyEngine, Event, EventBus
    from tests.unit.test_choreography_role_scripts import Inventory, Shop, checkout

    async def main():
        bus = EventBus()
        engine = ChoreographyEngine(bus, choreography=checkout, saga_log="sqlite://" + sys.argv[1])
        shop = Shop()
        engine.register(Inventory(shop))
        await engine.start()
        await bus.publish(Event("order.created", {}, saga_id="t-1"))
        await engine.stop()
        assert shop.done == ["reserve"]

    asyncio.run(main())
    """
)


def test_the_process_exits_after_stop_with_a_saga_log_url(tmp_path):
    """ADR-044's prototype stayed alive 25 s on the state the engine built (#767)."""
    root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": root}
    done = subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", SCRIPT, str(tmp_path / "s.db")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=root,
        env=env,
    )
    assert done.returncode == 0, done.stderr
