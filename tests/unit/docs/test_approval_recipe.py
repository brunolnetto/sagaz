"""The recipe of docs/library/waiting-for-a-person.md holds in each case it lists (#975)."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from sagaz.choreography import Event

SOURCE = Path(__file__).resolve().parents[3] / "docs/library/examples/code/approval.py"
pytestmark = pytest.mark.filterwarnings("ignore:.*completion_events:DeprecationWarning")


@pytest.fixture(scope="module")
def recipe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("approval_recipe", SOURCE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    disabled = logging.root.manager.disable
    try:
        spec.loader.exec_module(module)
    finally:
        logging.disable(disabled)  # the script silences logging for its own output
    return module


async def submit(orders: Any, deadline: float = 3600, **data: Any) -> None:
    await orders.submit("o-1", data, deadline=deadline)


async def ended(recipe: ModuleType, tracker: Any) -> str:
    async with asyncio.timeout(10):
        return await recipe.ended(tracker, "o-1")


def kinds(bus: Any) -> list[str]:
    return [e.event_type for e in bus.published]


async def test_approved(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders)
        assert (await tracker.status("o-1")).status == "executing"
        assert await approvals.answer("o-1", approved=True, by="ana", why="ok") == (
            "order.approved by ana"
        )
        assert await ended(recipe, tracker) == "completed"
        (approved,) = [e for e in approvals.bus.published if e.event_type == "order.approved"]
        assert (approved.data["by"], approved.data["why"]) == ("ana", "ok")
        assert approved.data["at"]
        # It continues the transaction: the actions before it are its ancestors.
        assert [who for _, who in approved.lineage] == ["orders", "approvals"]


async def test_refused_compensates_at_once(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders)  # its deadline is an hour away
        await approvals.answer("o-1", approved=False, by="bob", why="over budget")
        assert await ended(recipe, tracker) == "rolled_back"
        assert "order.shipped" not in kinds(approvals.bus)


async def test_expired_then_a_late_answer(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders, deadline=0.05)
        assert await ended(recipe, tracker) == "rolled_back"
        assert (await approvals.answer("o-1", approved=True, by="ana")).startswith("too late")
        assert "order.approved" not in kinds(approvals.bus)


async def test_an_answer_published_after_the_compensation_ships_nothing(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders, deadline=0.05)
        (request,) = [e for e in approvals.bus.published if e.event_type == "approval.requested"]
        assert await ended(recipe, tracker) == "rolled_back"
        async with asyncio.timeout(10):  # the compensation reached shipping too
            while "shipping" not in (await tracker.status("o-1")).compensated_by:
                await asyncio.sleep(0.01)
        late = Event("order.approved", {"by": "ana"}, source="approvals").caused_by(request)
        await approvals.bus.publish(late)
        assert "order.shipped" not in kinds(approvals.bus)
        assert (await tracker.status("o-1")).status == "rolled_back"


async def test_a_duplicate_and_a_second_opinion(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders)
        said = await asyncio.gather(
            approvals.answer("o-1", approved=True, by="ana"),
            approvals.answer("o-1", approved=True, by="ana"),
            approvals.answer("o-1", approved=False, by="bob"),
        )
        assert said == ["order.approved by ana"] * 3
        assert await ended(recipe, tracker) == "completed"
        await orders.relay.relay()  # the tracker reads the log; the bus gets it from the outbox
        assert kinds(approvals.bus).count("order.shipped") == 1


async def test_who_may_not_answer(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, tracker):
        await submit(orders)
        assert await approvals.answer("o-1", approved=True, by="eve") == "eve may not answer"
        assert await approvals.answer("o-9", approved=True, by="ana") == "unknown request"
        assert (await tracker.status("o-1")).status == "executing"


async def test_the_answer_after_a_restart(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, _, _):
        await submit(orders, provider_id="req_77")
    async with recipe.service(tmp_path) as (_, approvals, tracker):
        await approvals.answer("req_77", approved=True, by="bank")  # as a webhook does
        assert await ended(recipe, tracker) == "completed"


async def test_the_deadline_after_a_restart(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, _, tracker):
        await submit(orders, deadline=0.4)
        assert (await tracker.status("o-1")).status == "executing"
    async with recipe.service(tmp_path) as (_, _, tracker):
        assert await ended(recipe, tracker) == "rolled_back"


async def test_a_process_that_died_before_publishing_the_answer(recipe, tmp_path):
    async with recipe.service(tmp_path) as (orders, approvals, _):
        await submit(orders)

        async def died(event: Event) -> None:
            msg = "killed"
            raise RuntimeError(msg)

        approvals.bus, bus = type("Dead", (), {"publish": staticmethod(died)}), approvals.bus
        with pytest.raises(RuntimeError, match="killed"):
            await approvals.answer("o-1", approved=True, by="ana")
        assert "order.approved" not in kinds(bus)
    async with recipe.service(tmp_path) as (_, approvals, tracker):
        assert await approvals.answer("o-1", approved=True, by="ana") == "order.approved by ana"
        assert await ended(recipe, tracker) == "completed"
