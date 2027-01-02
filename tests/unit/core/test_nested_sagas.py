"""A saga as a step of another saga: a node (#710, #712, #713, #714).

The four saga-in-a-step scenarios of #677 end right, with the pivot derived per run, a
completed child undone as far as its category allows, a child that stops stopping its
parent, and a child run again with the same id read back or continued.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

import pytest

from sagaz import RecoveryAction, Saga, SagaFailedError, action, compensate, forward_recovery
from sagaz.core.config import SagaConfig
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.nesting import (
    NodeFailedError,
    NodeOutcome,
    child_id,
    run_node,
    undo_node,
)
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.types import SagaStatus


def payment(
    log: list[str],
    *,
    fail: str | None = None,
    pivot: bool = True,
    broken_undo: bool = False,
    manual: bool = False,
    gate: asyncio.Event | None = None,
) -> type[Saga]:
    """authorize -> capture (pivot) -> receipt, as #677's probes."""

    class Payment(Saga):
        saga_name = "payment"

        @action("authorize")
        async def authorize(self, ctx: dict[str, Any]) -> None:
            log.append("authorize")

        @compensate("authorize")
        async def void(self, ctx: dict[str, Any]) -> None:
            if broken_undo:
                msg = "bank offline"
                raise RuntimeError(msg)
            log.append("void")

        @action("capture", depends_on=["authorize"], pivot=pivot)
        async def capture(self, ctx: dict[str, Any]) -> dict[str, Any]:
            log.append("capture")
            return {"captured": ctx.get("amount")}

        @action("receipt", depends_on=["capture"], max_retries=0)
        async def receipt(self, ctx: dict[str, Any]) -> None:
            if gate is not None:
                await gate.wait()
            if fail == "receipt":
                msg = "printer down"
                raise RuntimeError(msg)
            log.append("receipt")

        @compensate("receipt")
        async def unprint(self, ctx: dict[str, Any]) -> None:
            log.append("UNPRINT")

        if manual:

            @forward_recovery("receipt")
            async def recover(self, ctx: dict[str, Any], error: Exception) -> RecoveryAction:
                return RecoveryAction.MANUAL_INTERVENTION

    return Payment


def order(log: list[str], child: type[Saga], *, ship_fails: bool = False) -> Saga:
    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx: dict[str, Any]) -> None:
            log.append("reserve")

        @compensate("reserve")
        async def release(self, ctx: dict[str, Any]) -> None:
            log.append("RELEASE")

        @action("pay", depends_on=["reserve"], saga=child)
        async def pay(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"amount": 10}

        @action("ship", depends_on=["pay"], max_retries=0)
        async def ship(self, ctx: dict[str, Any]) -> None:
            if ship_fails:
                msg = "no carrier"
                raise RuntimeError(msg)
            log.append("ship")

    return Order()


async def outcome_of(saga: Saga) -> tuple[str, dict[str, Any] | None]:
    try:
        result = await saga.run({})
    except SagaFailedError as failure:
        return failure.status.value, None
    return "completed", result


SCENARIOS = {
    # #677's four saga-in-a-step scenarios, then the outcomes of the node contract.
    "1. child fails after its pivot": (
        {"fail": "receipt"},
        False,
        ["reserve", "authorize", "capture"],
        "partially_committed",
    ),
    "3. child completes with a pivot, a later step fails": (
        {},
        True,
        ["reserve", "authorize", "capture", "receipt", "UNPRINT"],
        "partially_committed",
    ),
    "child completes without a pivot, a later step fails": (
        {"pivot": False},
        True,
        ["reserve", "authorize", "capture", "receipt", "UNPRINT", "void", "RELEASE"],
        "rolled_back",
    ),
    "child fails before any pivot": (
        {"fail": "receipt", "pivot": False},
        False,
        ["reserve", "authorize", "capture", "void", "RELEASE"],
        "rolled_back",
    ),
    "child stops for a person": (
        {"fail": "receipt", "manual": True},
        False,
        ["reserve", "authorize", "capture"],
        "forward_recovery",
    ),
    "child's compensation fails": (
        {"fail": "receipt", "pivot": False, "broken_undo": True},
        False,
        ["reserve", "authorize", "capture", "RELEASE"],
        "failed",
    ),
    "everything completes": (
        {},
        False,
        ["reserve", "authorize", "capture", "receipt", "ship"],
        "completed",
    ),
}


class TestScenarios:
    @pytest.mark.parametrize(
        ("child", "ship_fails", "effects", "status"), SCENARIOS.values(), ids=SCENARIOS
    )
    async def test_it_ends_right(self, child, ship_fails, effects, status):
        log: list[str] = []
        parent = order(log, payment(log, **child), ship_fails=ship_fails)
        ended, result = await outcome_of(parent)
        # Compensations of one level run together: their order within it is free.
        assert (sorted(log), ended) == (sorted(effects), status)
        if result is not None:  # the child's context is the step's result, under its name
            assert result["pay"]["captured"] == 10

    async def test_the_child_runs_under_a_stable_id_with_the_context_the_method_built(self):
        log: list[str] = []
        storage = InMemorySagaLogStore()
        child = payment(log)
        parent = order(log, lambda: child(config=SagaConfig(saga_log=storage)))
        await parent.run({}, saga_id="o-1")
        stored = await storage.get_transaction(child_id("o-1", "pay"))
        assert stored.context["amount"] == 10
        assert stored.status == "completed"


def frozen(log: InMemorySagaLogStore) -> InMemorySagaLogStore:
    """What another process finds of *log* when its process dies now: a copy."""
    copy = InMemorySagaLogStore()
    for name in ("_transactions", "_activities", "_events", "_event_ids", "_log"):
        setattr(copy, name, deepcopy(getattr(log, name)))
    return copy


class TestDefinition:
    def test_saga_and_pivot_exclude_each_other(self):
        with pytest.raises(SagaDefinitionError, match="exclude each other"):

            class Bad(Saga):
                @action("pay", saga=payment([]), pivot=True)
                async def pay(self, ctx: dict[str, Any]) -> None: ...

    def test_saga_takes_a_saga_class_or_factory(self):
        with pytest.raises(SagaDefinitionError, match="takes a Saga subclass"):

            class Bad(Saga):
                @action("pay", saga="PaymentSaga")
                async def pay(self, ctx: dict[str, Any]) -> None: ...

    async def test_a_factory_that_returns_something_else_fails_the_step(self):
        class Bad(Saga):
            @action("pay", saga=lambda: object())
            async def pay(self, ctx: dict[str, Any]) -> None: ...

        with pytest.raises(SagaFailedError) as failure:
            await Bad().run({})
        assert "not a Saga" in str(failure.value.__cause__)

    def test_a_node_step_is_not_retried_unless_asked(self):
        class Parent(Saga):
            @action("pay", saga=payment([]))
            async def pay(self, ctx: dict[str, Any]) -> None: ...

            @action("pay_again", saga=payment([]), max_retries=2)
            async def again(self, ctx: dict[str, Any]) -> None: ...

        steps = {s.step_id: s for s in Parent()._steps}
        assert (steps["pay"].max_retries, steps["pay_again"].max_retries) == (0, 2)
        assert steps["pay"].compensation_fn is not None
        assert steps["pay"].compensation_max_retries == 0

    def test_a_node_step_has_its_compensation(self):
        with pytest.raises(SagaDefinitionError, match="two @compensate"):

            class Twice(Saga):
                @action("pay", saga=payment([]))
                async def pay(self, ctx: dict[str, Any]) -> None: ...

                @compensate("pay")
                async def refund(self, ctx: dict[str, Any]) -> None: ...

            Twice()


class TestCompensateCompleted:
    async def test_it_undoes_what_follows_the_pivot_and_keeps_the_rest(self):
        log: list[str] = []
        config = SagaConfig(saga_log=InMemorySagaLogStore())
        child = payment(log)
        await child(config=config).run({"amount": 1}, saga_id="p-1")
        assert (
            await child(config=config).compensate_completed("p-1") == SagaStatus.PARTIALLY_COMMITTED
        )
        assert log == ["authorize", "capture", "receipt", "UNPRINT"]

    async def test_without_a_pivot_it_is_rolled_back_and_listeners_hear_why(self):
        log: list[str] = []
        heard: list[str] = []

        class Ears:
            async def on_saga_failed(
                self, name: str, saga_id: str, ctx: Any, error: Exception
            ) -> None:
                heard.append(str(error.__cause__ or error))

        config = SagaConfig(saga_log=InMemorySagaLogStore())
        child = payment(log, pivot=False)
        await child(config=config).run({}, saga_id="p-2")
        later = child(config=config)
        later._instance_listeners = [Ears()]
        assert (
            await later.compensate_completed("p-2", reason="the order was cancelled")
            == SagaStatus.ROLLED_BACK
        )
        assert sorted(log[-2:]) == ["UNPRINT", "void"]
        assert any("the order was cancelled" in h for h in heard)

    async def test_only_a_completed_saga_and_a_failed_compensation_says_so(self):
        log: list[str] = []
        config = SagaConfig(saga_log=InMemorySagaLogStore())
        child = payment(log, pivot=False, broken_undo=True)
        await child(config=config).run({}, saga_id="p-3")
        assert await child(config=config).compensate_completed("p-3") == SagaStatus.FAILED
        with pytest.raises(ValueError, match="not completed"):
            await child(config=config).compensate_completed("p-3")


class TestIdentity:
    async def test_a_node_run_again_reads_its_stored_outcome(self):
        log: list[str] = []
        storage = InMemorySagaLogStore()
        child = payment(log, fail="receipt")
        first = await run_node(child(config=SagaConfig(saga_log=storage)), {}, "n-1")
        again = await run_node(child(config=SagaConfig(saga_log=storage)), {}, "n-1")
        assert (first.status, first.pivot_reached, first.resumed) == (
            SagaStatus.PARTIALLY_COMMITTED,
            True,
            False,
        )
        assert (again.status, again.pivot_reached, again.resumed) == (
            SagaStatus.PARTIALLY_COMMITTED,
            True,
            True,
        )
        assert log.count("authorize") == 1  # not run twice

    async def test_a_run_a_process_left_executing_continues(self):
        log: list[str] = []
        gate = asyncio.Event()
        storage = InMemorySagaLogStore()
        child = payment(log, gate=gate)
        running = asyncio.create_task(
            run_node(child(config=SagaConfig(saga_log=storage)), {}, "n-2")
        )
        # Until capture is stored completed, not only run: a slow runner froze it in doubt.
        while ("capture", "completed") not in [
            (a.name, a.status) for a in await storage.activities("n-2")
        ]:
            await asyncio.sleep(0.01)
        # The process "dies": its storage is what another process finds.
        crashed = frozen(storage)
        assert (await crashed.get_transaction("n-2")).status == "executing"
        gate.set()
        resumed = await run_node(payment(log)(config=SagaConfig(saga_log=crashed)), {}, "n-2")
        assert (resumed.status, resumed.resumed) == (SagaStatus.COMPLETED, True)
        assert log.count("authorize") == 1
        assert log.count("capture") == 1
        await running

    async def test_a_run_still_alive_elsewhere_is_not_doubled(self):
        log: list[str] = []
        gate = asyncio.Event()
        storage, leases = InMemorySagaLogStore(), InMemorySagaStorage()
        child = payment(log, gate=gate)
        running = asyncio.create_task(
            run_node(child(config=SagaConfig(saga_log=storage, storage=leases)), {}, "n-3")
        )
        while "capture" not in log:
            await asyncio.sleep(0.01)
        from sagaz.core.exceptions import SagaAlreadyExistsError

        with pytest.raises(SagaAlreadyExistsError):  # its run lease is held
            await run_node(child(config=SagaConfig(saga_log=storage, storage=leases)), {}, "n-3")
        gate.set()
        assert (await running).completed

    async def test_undo_node_does_nothing_for_a_node_that_did_not_complete(self):
        outcome = NodeOutcome("x", SagaStatus.ROLLED_BACK, False)
        assert await undo_node(payment([])(), outcome, "why") is None
        assert "ended rolled_back" in str(NodeFailedError("pay", outcome))


def stored_order(log: list[str], storage: InMemorySagaLogStore, **child: Any) -> Saga:
    """``order`` with the parent and its node both on the saga log *storage*."""

    def node() -> Saga:
        return payment(log, **child)(config=SagaConfig(saga_log=storage))

    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx: dict[str, Any]) -> None:
            log.append("reserve")

        @action("pay", depends_on=["reserve"], saga=node)
        async def pay(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"amount": 10}

    return Order(config=SagaConfig(saga_log=storage))


class TestNodeFailures:
    async def test_a_completed_node_whose_undo_fails_fails_the_parent(self):
        log: list[str] = []
        status, _ = await outcome_of(
            order(log, payment(log, pivot=False, broken_undo=True), ship_fails=True)
        )
        assert status == "failed"
        assert "void" not in log

    async def test_a_parent_compensated_in_another_process_reads_its_node_back(self):
        log: list[str] = []
        storage = InMemorySagaLogStore()
        await stored_order(log, storage, pivot=False).run({}, saga_id="o-1")

        later = stored_order(log, storage, pivot=False)  # a new process: no outcome in memory
        assert await later.compensate_completed("o-1") == SagaStatus.ROLLED_BACK
        assert "void" in log

    async def test_a_node_continued_after_a_crash_can_fail_too(self):
        log: list[str] = []
        gate = asyncio.Event()
        storage = InMemorySagaLogStore()
        running = asyncio.create_task(
            run_node(payment(log, gate=gate)(config=SagaConfig(saga_log=storage)), {}, "n-4")
        )
        while "capture" not in log:
            await asyncio.sleep(0.01)
        crashed = frozen(storage)
        gate.set()
        resumed = await run_node(
            payment(log, fail="receipt")(config=SagaConfig(saga_log=crashed)), {}, "n-4"
        )
        assert (resumed.status, resumed.resumed) == (SagaStatus.PARTIALLY_COMMITTED, True)
        await running

    async def test_a_stored_outcome_needs_a_storage(self):
        from sagaz.core.exceptions import SagaError
        from sagaz.core.nesting import stored_outcome

        with pytest.raises(SagaError, match="cannot be read"):
            await stored_outcome(payment([])(), "n-5")

    async def test_only_an_executing_run_is_continued(self):
        storage = InMemorySagaLogStore()
        child = payment([])(config=SagaConfig(saga_log=storage))
        await child.run({}, saga_id="n-6")

        with pytest.raises(ValueError, match="not executing"):
            await child._resume_engine().continue_interrupted("n-6")
