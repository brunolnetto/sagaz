"""A saga that fails after a pivot records its own event and log status (#720).

The contract is docs/reference/saga-lifecycle.md: ``SagaPartiallyCommitted`` (ended)
and ``SagaStoppedForRecovery`` (open), recorded where ``SagaRolledBack`` or
``SagaFailed`` was, following ``_failure_status()``.
"""

from __future__ import annotations

import pytest

from sagaz import RecoveryAction, Saga, SagaFailedError, SagaStatus, action, compensate
from sagaz import forward_recovery as recovery
from sagaz.core.config import SagaConfig
from sagaz.core.execution.step_statechart import step_state_value
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


def order(log, answers=None, *, undo_pack_fails=False, config=None, **meta):
    """reserve -> charge (pivot) -> pack -> ship, recorded on the unified log *log*.

    *answers* are what ship's forward recovery handler returns, in turn; without them,
    ship has no handler.
    """

    class Order(Saga):
        saga_name = "order"

        class Meta:
            storage_layout = "unified"
            saga_log = log

        @action("reserve")
        async def reserve(self, ctx):
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx):
            pass

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx):
            return {"charged": True}

        @compensate("charge")
        async def refund(self, ctx):
            pass

        @action("pack", depends_on=["charge"])
        async def pack(self, ctx):
            return {"packed": True}

        @compensate("pack")
        async def unpack(self, ctx):
            if undo_pack_fails:
                msg = "conveyor jammed"
                raise RuntimeError(msg)

        @action("ship", depends_on=["pack"])
        async def ship(self, ctx):
            msg = "no truck"
            raise RuntimeError(msg)

        if answers is not None:

            @recovery("ship", **meta)
            async def recover_ship(self, ctx, error):
                answer = answers.pop(0) if answers else RecoveryAction.MANUAL_INTERVENTION
                return answer(ctx) if callable(answer) else answer

    return Order(config=config or SagaConfig(metrics=False, logging=False, default_max_retries=0))


async def run_failing(saga, saga_id="o-1") -> SagaFailedError:
    with pytest.raises(SagaFailedError) as raised:
        await saga.run({"order": 7}, saga_id=saga_id)
    return raised.value


async def recorded(log, tid="o-1"):
    events = await log.events(tid)
    return await log.get_transaction(tid), [e.event_type for e in events], events[-1]


class TestPartiallyCommitted:
    async def test_recorded_as_partially_committed_with_what_stays_done(self, log):
        failure = await run_failing(order(log))
        assert failure.status == SagaStatus.PARTIALLY_COMMITTED
        transaction, types, last = await recorded(log)
        assert types[-3:] == ["CompensationStarted", "StepCompensated", "SagaPartiallyCommitted"]
        assert "SagaRolledBack" not in types
        assert last.payload["failed_step"] == "ship"
        assert last.payload["error_type"] == "RuntimeError"
        assert last.payload["error_message"] == "no truck"
        assert last.payload["pivot_steps"] == ["charge"]
        assert last.payload["kept_steps"] == ["reserve", "charge"]  # execution order
        assert last.payload["duration_ms"] >= 0
        assert transaction.status == "partially_committed"
        assert transaction.ended_at is not None  # ended
        assert transaction.context["charged"] is True

    async def test_a_failed_compensation_wins_over_partially_committed(self, log):
        failure = await run_failing(order(log, undo_pack_fails=True))
        assert failure.status == SagaStatus.FAILED
        transaction, types, _last = await recorded(log)
        assert types[-1] == "SagaFailed"
        assert transaction.status == "failed"

    async def test_compensate_pivot_rolls_back(self, log):
        failure = await run_failing(order(log, [RecoveryAction.COMPENSATE_PIVOT]))
        assert failure.status == SagaStatus.ROLLED_BACK
        transaction, types, _last = await recorded(log)
        assert types[-1] == "SagaRolledBack"
        assert transaction.status == "rolled_back"


class TestStoppedForRecovery:
    async def test_recorded_open_with_no_compensation_started(self, log):
        failure = await run_failing(order(log, [RecoveryAction.MANUAL_INTERVENTION]))
        assert failure.status == SagaStatus.FORWARD_RECOVERY
        transaction, types, last = await recorded(log)
        assert "CompensationStarted" not in types  # nothing was compensated
        assert types[-2:] == ["StepFailed", "SagaStoppedForRecovery"]
        assert last.payload == {
            "failed_step": "ship",
            "error_type": "RuntimeError",
            "error_message": "no truck",
            "pivot_steps": ["charge"],
            "reason": "manual_intervention",
            "attempts": 1,
            "duration_ms": last.payload["duration_ms"],
            "reversible": False,
            "saga_name": "order",
            "metadata": {},
        }
        assert transaction.status == "forward_recovery"
        assert transaction.ended_at is None  # open: the saga waits for a person
        assert transaction.context["packed"] is True  # written: a person needs it
        assert transaction.updated_at >= transaction.started_at  # when it stopped

    async def test_forward_recovery_wins_over_a_pivot(self, log):
        await run_failing(order(log, [RecoveryAction.MANUAL_INTERVENTION]))
        _transaction, types, _last = await recorded(log)
        assert "SagaPartiallyCommitted" not in types
        assert "SagaFailed" not in types

    @pytest.mark.parametrize(
        ("answers", "meta", "reason", "attempts"),
        [
            ([RecoveryAction.RETRY] * 5, {"max_retries": 2}, "retries_exhausted", 3),
            ([lambda ctx: 1 / 0], {}, "handler_error", 1),
            (["retry please"], {}, "invalid_answer", 1),
        ],
    )
    async def test_the_reason_and_the_attempts(self, log, answers, meta, reason, attempts):
        await run_failing(order(log, list(answers), **meta))
        _transaction, _types, last = await recorded(log)
        assert last.event_type == "SagaStoppedForRecovery"
        assert (last.payload["reason"], last.payload["attempts"]) == (reason, attempts)


class TestResumedCompensation:
    async def test_a_resumed_compensation_after_a_pivot_is_partially_committed(self, log):
        storage = InMemorySagaStorage()
        names = ("reserve", "charge", "pack", "ship")
        states = {"reserve": "tainted", "charge": "completed", "pack": "completed"}
        states["ship"] = "failed"
        configuration = [
            "active",
            "lifecycle",
            "compensating",
            "steps",
            *(step_state_value(n) for n in names),
            *(step_state_value(n, s) for n, s in states.items()),
        ]
        steps = [
            {"name": "reserve", "status": "completed", "executed_at": "2026-01-01T00:00:01"},
            {"name": "charge", "status": "completed", "executed_at": "2026-01-01T00:00:02"},
            {"name": "pack", "status": "completed", "executed_at": "2026-01-01T00:00:03"},
            {"name": "ship", "status": "failed", "error": "no truck"},
        ]
        await storage.save_saga_state(
            "o-5", "order", SagaStatus.COMPENSATING, steps, {}, configuration=configuration
        )
        config = SagaConfig(storage=storage, use_step_statechart=True, metrics=False, logging=False)
        saga = order(log, config=config)
        assert await saga.resume_compensation("o-5") == SagaStatus.PARTIALLY_COMMITTED
        transaction, types, last = await recorded(log, "o-5")
        assert types[-1] == "SagaPartiallyCommitted"
        assert "SagaRolledBack" not in types
        assert last.payload["failed_step"] == "ship"
        assert last.payload["error_message"] == "no truck"
        assert last.payload["pivot_steps"] == ["charge"]
        assert last.payload["kept_steps"] == ["reserve", "charge"]
        assert (transaction.status, transaction.ended_at is not None) == (
            "partially_committed",
            True,
        )


class _Crash(BaseException):
    """The process dies: nothing after it runs."""


class TestResumedFromTheLogAlone:
    """``resume_compensation`` rebuilds the step chart from the log, with no storage (3.0)."""

    def crashing(self, log, calls: list, *, crash: bool) -> Saga:
        class Order(Saga):
            saga_name = "order"

            class Meta:
                storage_layout = "unified"
                saga_log = log

            @action("reserve")
            async def reserve(self, ctx):
                return {"reserved": True}

            @compensate("reserve")
            async def release(self, ctx):
                calls.append("release")

            @action("charge", depends_on=["reserve"], pivot=True)
            async def charge(self, ctx):
                return {"charged": True}

            @action("pack", depends_on=["charge"])
            async def pack(self, ctx):
                return {"packed": True}

            @compensate("pack")
            async def unpack(self, ctx):
                calls.append(("unpack", ctx.get("packed"), ctx.get("order")))
                if crash:
                    raise _Crash

            @action("ship", depends_on=["pack"])
            async def ship(self, ctx):
                msg = "no truck"
                raise RuntimeError(msg)

        config = SagaConfig(
            use_step_statechart=True, metrics=False, logging=False, default_max_retries=0
        )
        return Order(config=config)

    async def test_a_compensation_a_crash_cut_short_finishes_from_the_log(self, log):
        calls: list = []
        with pytest.raises(_Crash):
            await self.crashing(log, calls, crash=True).run({"order": "o"}, saga_id="o-1")
        assert (await log.get_transaction("o-1")).status == "compensating"
        resumed = await self.crashing(log, calls, crash=False).resume_compensation("o-1")
        assert resumed == SagaStatus.PARTIALLY_COMMITTED
        assert calls == [("unpack", True, "o")] * 2  # the context came back from the log
        assert "release" not in calls  # reserve is before the completed pivot: tainted
        assert (await log.get_transaction("o-1")).status == "partially_committed"

    async def test_an_ended_run_has_nothing_to_resume(self, log):
        calls: list = []
        saga = self.crashing(log, calls, crash=False)
        with pytest.raises(SagaFailedError):
            await saga.run({}, saga_id="o-2")
        with pytest.raises(ValueError, match="nothing to resume"):
            await self.crashing(log, calls, crash=False).resume_compensation("o-2")

    async def test_an_unknown_run_is_refused(self, log):
        with pytest.raises(ValueError, match="no stored state"):
            await self.crashing(log, [], crash=False).resume_compensation("missing")
