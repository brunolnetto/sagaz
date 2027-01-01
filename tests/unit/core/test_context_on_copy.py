"""Steps and hooks run on a copy of the context, on both engines (ADR-046 section 10, 7; #1120).

Each test runs on the 3.x engine and on the experimental kernel shell.
"""

from __future__ import annotations

import asyncio
import warnings
from dataclasses import dataclass
from typing import Any

import pytest

from sagaz import Saga, SagaConfig
from sagaz.core.decorators._kernel_plan import SWITCH
from sagaz.core.decorators._on_copy import ContextCopy
from sagaz.core.storage.saga_log import InMemorySagaLogStore

IN_PLACE = "changed the context in place"


@pytest.fixture(params=["3.x", "shell"])
def engine(request, monkeypatch):
    monkeypatch.setenv(SWITCH, "1" if request.param == "shell" else "0")
    return request.param


def _saga(log: InMemorySagaLogStore | None = None) -> Saga:
    return Saga(name="order", config=SagaConfig(saga_log=log or InMemorySagaLogStore()))


async def _done(ctx: dict[str, Any]) -> dict[str, Any]:
    return {"done": True}


@dataclass
class Order:
    status: str = "new"


class TestTheDiff:
    def test_added_and_changed_keys_are_the_changes(self):
        work = ContextCopy({"a": 1, "items": [1], "same": {"x": [1]}})
        work.value["a"] = 2
        work.value["items"].append(2)
        work.value["new"] = "n"
        assert work.changes() == {"a": 2, "items": [1, 2], "new": "n"}

    def test_the_original_is_left_alone(self):
        original = {"items": [1], "nested": {"list": [1]}}
        work = ContextCopy(original)
        work.value["items"].append(2)
        work.value["nested"]["list"].append(2)
        assert original == {"items": [1], "nested": {"list": [1]}}

    def test_a_deleted_key_is_not_carried(self):
        work = ContextCopy({"a": 1})
        del work.value["a"]
        assert work.changes() == {}

    def test_other_objects_are_shared_not_copied(self):
        order = Order()
        work = ContextCopy({"order": order})
        work.value["order"].status = "paid"
        assert order.status == "paid"
        assert work.changes() == {}


class TestHooks:
    async def test_a_returned_dict_updates_the_context_without_a_warning(self, engine):
        saga = _saga()
        saga.add_step("a", _done)
        saga._step_registry["a"].on_success = lambda ctx, step, result: {"seen": result}
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = await saga.run({}, saga_id="s-1")
        assert result["seen"] == {"done": True}

    async def test_an_in_place_change_still_works_with_a_deprecation_warning(self, engine):
        def on_enter(ctx: dict[str, Any], step: str) -> None:
            ctx["entered"] = step

        saga = _saga()
        saga.add_step("a", _done)
        saga._step_registry["a"].on_enter = on_enter
        with pytest.warns(DeprecationWarning, match=IN_PLACE):
            result = await saga.run({}, saga_id="s-1")
        assert result["entered"] == "a"

    async def test_the_hook_sees_the_changes_of_the_hooks_before_it(self, engine):
        saga = _saga()
        saga.add_step("a", _done)
        step = saga._step_registry["a"]
        step.on_enter = lambda ctx, name: {"trail": ["enter"]}
        step.on_success = lambda ctx, name, result: {"trail": [*ctx["trail"], "success"]}
        step.on_exit = lambda ctx, name: {"trail": [*ctx["trail"], "exit"]}
        result = await saga.run({}, saga_id="s-1")
        assert result["trail"] == ["enter", "success", "exit"]

    async def test_a_failing_hook_does_not_fail_the_saga(self, engine):
        def on_exit(ctx: dict[str, Any], step: str) -> None:
            msg = "broken hook"
            raise RuntimeError(msg)

        saga = _saga()
        saga.add_step("a", _done)
        saga._step_registry["a"].on_exit = on_exit
        assert (await saga.run({}, saga_id="s-1"))["done"] is True

    async def test_the_log_records_the_changes(self, engine):
        log = InMemorySagaLogStore()
        saga = _saga(log)
        saga.add_step("a", _done)
        saga._step_registry["a"].on_success = lambda ctx, step, result: {"seen": True}
        await saga.run({}, saga_id="s-1")
        stored = await log.get_transaction("s-1")
        assert stored is not None
        assert stored.context["seen"] is True


class TestSteps:
    async def test_an_in_place_change_of_a_step_is_kept_and_recorded(self, engine):
        async def action(ctx: dict[str, Any]) -> None:
            ctx["charged"] = True

        log = InMemorySagaLogStore()
        saga = _saga(log)
        saga.add_step("a", action)
        assert (await saga.run({}, saga_id="s-1"))["charged"] is True
        stored = await log.get_transaction("s-1")
        assert stored is not None
        assert stored.context["charged"] is True

    async def test_parallel_steps_no_longer_see_each_other_while_they_run(self, engine):
        seen: list[object] = []

        async def writer(ctx: dict[str, Any]) -> None:
            ctx["shared"] = "from b"
            await asyncio.sleep(0.05)

        async def reader(ctx: dict[str, Any]) -> None:
            await asyncio.sleep(0.02)
            seen.append(ctx.get("shared"))

        saga = _saga()
        saga.add_step("a", _done)
        saga.add_step("b", writer, depends_on=["a"])
        saga.add_step("c", reader, depends_on=["a"])
        result = await saga.run({}, saga_id="s-1")
        assert seen == [None], "the channel through the shared dict is gone"
        assert result["shared"] == "from b", "the change counts once the step returned"
