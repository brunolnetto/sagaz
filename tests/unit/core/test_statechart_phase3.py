"""StateChart phase 3: the declarative engine and pivot/taint states (ADR-040, #522)."""

from __future__ import annotations

import asyncio

import pytest
from statemachine.exceptions import TransitionNotAllowed

from sagaz.core.config import SagaConfig
from sagaz.core.decorators import Saga, compensate, step
from sagaz.core.exceptions import SagaDefinitionError, SagaFailedError
from sagaz.core.execution.step_statechart import (
    build_step_statechart,
    configuration_values,
    step_state_value,
    step_states,
)
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import TRANSACTION_MARKER, InMemorySagaLogStore
from sagaz.core.types import SagaStatus

NAMES = ("reserve", "charge", "ship")


class Host:
    steps = [object()]
    completed_steps = [object()]


class TestPivotStates:
    async def chart(self, pivots=frozenset()):
        chart = build_step_statechart(("a", "b"), frozenset(pivots))(Host())
        await chart.activate_initial_state()
        await chart.start()
        for i in (0, 1):
            await chart.send(f"s{i}__start")
            await chart.send(f"s{i}__succeed")
        return chart

    async def test_a_tainted_step_cannot_be_compensated(self):
        chart = await self.chart()
        await chart.send("s0__taint")
        assert step_states(("a", "b"), configuration_values(chart))["a"] == "tainted"
        with pytest.raises(TransitionNotAllowed):
            await chart.send("s0__compensate")
        await chart.send("s1__compensate")  # an untainted step still can

    async def test_a_pivot_cannot_be_compensated(self):
        chart = await self.chart(pivots={"b"})
        with pytest.raises(TransitionNotAllowed):
            await chart.send("s1__compensate")
        await chart.send("s0__compensate")

    def test_pivots_are_part_of_the_chart_class(self):
        plain = build_step_statechart(("a", "b"))
        assert build_step_statechart(("a", "b"), frozenset({"b"})) is not plain
        assert build_step_statechart(("a", "b"), frozenset({"b"})).pivots == frozenset({"b"})
        with pytest.raises(ValueError, match="pivots must be steps"):
            build_step_statechart(("a",), frozenset({"z"}))


# -- declarative sagas ----------------------------------------------------------------


class ProcessDied(BaseException):
    """The process running the saga dies: nothing after it runs, nothing more is stored.

    A ``BaseException``, so the engine neither handles it nor compensates on it. A
    cancellation no longer simulates a death: a cancelled run compensates (#969).
    """


def order_saga(calls, seen, *, fail="ship", pivot=False, bad_undo=(), die_in_undo=None):
    """reserve -> charge (pivot?) -> notify -> ship."""

    class Order(Saga):
        saga_name = "order"

        @step("reserve")
        async def reserve(self, ctx):
            calls.append("do:reserve")

        @step("charge", depends_on=["reserve"], pivot=pivot)
        async def charge(self, ctx):
            calls.append("do:charge")

        @step("notify", depends_on=["charge"])
        async def notify(self, ctx):
            calls.append("do:notify")

        @step("ship", depends_on=["notify"])
        async def ship(self, ctx):
            seen["ship"] = self.get_step_states()
            calls.append("do:ship")
            if fail == "ship":
                msg = "no truck"
                raise ValueError(msg)

        async def _undo(self, name):
            seen[f"undo:{name}"] = self.get_step_states()
            calls.append(f"undo:{name}")
            if name == die_in_undo:
                raise ProcessDied
            if name in bad_undo:
                msg = f"cannot undo {name}"
                raise RuntimeError(msg)

        @compensate("reserve")
        async def undo_reserve(self, ctx):
            await self._undo("reserve")

        @compensate("charge")
        async def undo_charge(self, ctx):
            await self._undo("charge")

        @compensate("notify")
        async def undo_notify(self, ctx):
            await self._undo("notify")

    return Order


def config(log=None, flag=True, storage=None):
    """Sagas of one test share *log*, where their runs are recorded (3.0)."""
    return SagaConfig(
        saga_log=log, storage=storage, use_step_statechart=flag, metrics=False, logging=False
    )


async def stored(log, saga_id):
    """The run's status and step states, as the log records them."""
    transaction = await log.get_transaction(saga_id)
    steps = [a for a in await log.activities(saga_id) if a.name != TRANSACTION_MARKER]
    return transaction, {a.name: a.status for a in steps}


class TestDeclarative:
    async def test_a_successful_run(self):
        calls, seen = [], {}
        saga = order_saga(calls, seen, fail=None)(config=config())
        await saga.run({})
        assert saga.state_configuration == ["completed"]
        assert seen["ship"] == {
            "reserve": "completed",
            "charge": "completed",
            "notify": "completed",
            "ship": "executing",
        }

    async def test_a_compensated_failure_is_stored_with_its_configuration(self):
        log, calls, seen = InMemorySagaLogStore(), [], {}
        saga = order_saga(calls, seen)(config=config(log))
        with pytest.raises(SagaFailedError, match="no truck"):
            await saga.run({}, saga_id="o-1")
        assert calls[-3:] == ["undo:notify", "undo:charge", "undo:reserve"]
        assert seen["undo:reserve"]["charge"] == "compensated"
        assert seen["undo:reserve"]["ship"] == "failed"
        assert (await log.get_transaction("o-1")).status == "rolled_back"
        assert saga.state_configuration == ["rolled_back"]

    @pytest.mark.parametrize("flag", [False, True])
    async def test_a_failed_compensation_is_stored_as_failed(self, flag):
        log = InMemorySagaLogStore()
        saga = order_saga([], {}, bad_undo=("charge",))(config=config(log, flag))
        with pytest.raises(SagaFailedError):
            await saga.run({}, saga_id="o-2")
        assert (await log.get_transaction("o-2")).status == "failed"  # was rolled_back
        assert saga.state_configuration == (["failed"] if flag else [])

    async def test_a_pivot_taints_its_ancestors(self):
        calls, seen = [], {}
        saga = order_saga(calls, seen, pivot=True)(config=config())
        with pytest.raises(SagaFailedError):
            await saga.run({})
        assert seen["ship"]["reserve"] == "tainted"
        assert seen["ship"]["charge"] == "completed"  # the pivot itself
        assert [c for c in calls if c.startswith("undo")] == ["undo:notify"]
        assert saga.state_configuration == ["rolled_back"]

    async def test_the_flag_changes_nothing_but_the_configuration(self):
        outcomes = {}
        for flag in (False, True):
            for pivot in (False, True):
                calls = []
                log = InMemorySagaLogStore()
                saga = order_saga(calls, {}, pivot=pivot)(config=config(log, flag))
                with pytest.raises(SagaFailedError):
                    await saga.run({}, saga_id="o")
                transaction, steps = await stored(log, "o")
                outcomes[flag, pivot] = (calls, transaction.status, steps["reserve"])
        assert outcomes[False, False] == outcomes[True, False]
        assert outcomes[False, True] == outcomes[True, True]

    def test_where_the_flag_comes_from(self):
        cls = order_saga([], {})
        assert cls(config=config(flag=True)).use_step_statechart is True
        assert cls(config=config(flag=False)).use_step_statechart is False
        assert cls(config=config(flag=True), use_step_statechart=False).use_step_statechart is False

        class On(cls):
            use_step_statechart = True

        assert On(config=config(flag=False)).use_step_statechart is True

    async def test_an_empty_saga_has_no_chart_and_does_not_run(self):
        saga = Saga("empty", config=config())
        with pytest.raises(SagaDefinitionError, match="has no steps"):
            await saga.run({})
        assert saga.state_configuration == []


class TestResume:
    async def interrupted(self, pivot=False):
        """A run whose process dies while compensating reserve, after notify and charge were."""
        log = InMemorySagaLogStore()
        saga = order_saga([], {}, pivot=pivot, die_in_undo="reserve")(config=config(log))
        with pytest.raises(ProcessDied):
            await saga.run({"order": 7}, saga_id="o-9")
        return log

    async def test_a_compensation_resumes_from_its_last_checkpoint(self):
        log = await self.interrupted()
        transaction, steps = await stored(log, "o-9")
        assert transaction.status == "compensating"
        assert steps == {
            "reserve": "completed",
            "charge": "compensated",
            "notify": "compensated",
            "ship": "failed",
        }
        calls = []
        saga = order_saga(calls, {})(config=config(log))
        assert await saga.resume_compensation("o-9") == SagaStatus.ROLLED_BACK
        assert calls == ["undo:reserve"]
        transaction, _ = await stored(log, "o-9")
        assert transaction.status == "rolled_back"
        assert saga.state_configuration == ["rolled_back"]
        assert transaction.context["order"] == 7

    async def test_resuming_an_executing_run_with_a_pivot(self):
        storage = InMemorySagaStorage()
        names = ("reserve", "charge", "notify", "ship")
        states = {"reserve": "tainted", "charge": "completed", "notify": "completed"}
        states["ship"] = "executing"
        configuration = [
            "active",
            "lifecycle",
            "executing",
            "steps",
            *(step_state_value(n) for n in names),
            *(step_state_value(n, s) for n, s in states.items()),
        ]
        await storage.save_saga_state(
            "o-5", "order", SagaStatus.EXECUTING, [], {}, configuration=configuration
        )
        calls = []
        saga = order_saga(calls, {}, pivot=True)(config=config(storage=storage))
        # reserve is tainted and charge is the pivot: they stay done (#570).
        assert await saga.resume_compensation("o-5") == SagaStatus.PARTIALLY_COMMITTED
        assert calls == ["undo:notify"]  # reserve tainted, charge the pivot, ship in doubt

    async def test_pending_compensations_are_what_a_resume_would_undo(self):
        log = await self.interrupted()
        calls = []
        saga = order_saga(calls, {})(config=config(log))
        assert await saga.pending_compensations("o-9") == ["reserve"]
        assert calls == []  # nothing was compensated by asking
        assert (await log.get_transaction("o-9")).status == "compensating"
        assert await saga.resume_compensation("o-9") == SagaStatus.ROLLED_BACK
        assert calls == ["undo:reserve"]

    async def test_pending_compensations_leave_out_tainted_pivot_and_in_doubt_steps(self):
        storage = InMemorySagaStorage()
        names = ("reserve", "charge", "notify", "ship")
        states = {"reserve": "tainted", "charge": "completed", "notify": "completed"}
        states["ship"] = "executing"
        configuration = [
            "active",
            "lifecycle",
            "executing",
            "steps",
            *(step_state_value(n) for n in names),
            *(step_state_value(n, s) for n, s in states.items()),
        ]
        await storage.save_saga_state(
            "o-5", "order", SagaStatus.EXECUTING, [], {}, configuration=configuration
        )
        saga = order_saga([], {}, pivot=True)(config=config(storage=storage))
        assert await saga.pending_compensations("o-5") == ["notify"]
        assert saga.in_doubt_steps() == ["ship"]

    async def test_pending_compensations_need_a_resumable_run(self):
        log = await self.interrupted()
        cls = order_saga([], {})
        with pytest.raises(ValueError, match="no stored state"):
            await cls(config=config(log)).pending_compensations("nope")
        await cls(config=config(log)).resume_compensation("o-9")
        with pytest.raises(ValueError, match="already ended"):
            await cls(config=config(log)).pending_compensations("o-9")

    async def test_a_resumed_compensation_that_fails(self):
        log = await self.interrupted()
        saga = order_saga([], {}, bad_undo=("reserve",))(config=config(log))
        assert await saga.resume_compensation("o-9") == SagaStatus.FAILED
        assert (await log.get_transaction("o-9")).status == "failed"

    async def test_what_cannot_be_resumed(self):
        log = await self.interrupted()
        cls = order_saga([], {})
        with pytest.raises(ValueError, match="use_step_statechart"):
            await cls(config=config(log, flag=False)).resume_compensation("o-9")
        with pytest.raises(ValueError, match="no stored state"):  # another log: not there
            await cls(config=config()).resume_compensation("o-9")
        with pytest.raises(ValueError, match="no stored state"):
            await cls(config=config(log)).resume_compensation("nope")
        await cls(config=config(log)).resume_compensation("o-9")
        with pytest.raises(ValueError, match="already ended"):
            await cls(config=config(log)).resume_compensation("o-9")
