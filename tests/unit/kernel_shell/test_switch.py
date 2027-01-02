"""The experimental switch of the kernel shell, what it refuses, and its own paths (#1118)."""

from __future__ import annotations

from typing import Any

import pytest

from sagaz import Saga, SagaConfig
from sagaz.core.decorators._execution import ExecutionEngine
from sagaz.core.decorators._kernel_plan import (
    OLD_SWITCH,
    SWITCH,
    build_plan,
    shell_refusal,
    shell_wanted,
)
from sagaz.core.decorators._kernel_shell import KernelShell
from sagaz.core.decorators._snapshots import snapshot_saga_id
from sagaz.core.exceptions import (
    SagaAlreadyExistsError,
    SagaDefinitionError,
    SagaFailedError,
    SagaPersistenceError,
)
from sagaz.core.replay import SagaSnapshot
from sagaz.core.retry import RetryPolicy
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.types import SagaStatus
from tests.unit.kernel_shell._scenarios import DeclinedError, fails, ok, undo


@pytest.fixture
def shell_runs(monkeypatch):
    """The sagas the shell ran, by name."""
    ran: list[str] = []
    original = KernelShell.run

    async def counted(self: KernelShell, *args: Any) -> Any:
        ran.append(self.engine._get_saga_name())
        return await original(self, *args)

    monkeypatch.setattr(KernelShell, "run", counted)
    monkeypatch.setenv(SWITCH, "1")
    return ran


def _simple(config: SagaConfig | None = None, **step: Any) -> Saga:
    saga = Saga(name="order", config=config or SagaConfig(saga_log=InMemorySagaLogStore()))
    saga.add_step("a", ok({"a": 1}), undo, **step)
    return saga


class TestTheSwitch:
    def test_the_shell_is_the_default(self, monkeypatch):
        monkeypatch.delenv(SWITCH, raising=False)
        monkeypatch.delenv(OLD_SWITCH, raising=False)
        assert shell_wanted(_simple())

    @pytest.mark.parametrize("value", ["0", "false", "No", "off"])
    def test_the_environment_opts_out(self, monkeypatch, value):
        monkeypatch.setenv(SWITCH, value)
        assert not shell_wanted(_simple())
        monkeypatch.setenv(SWITCH, "1")
        assert shell_wanted(_simple())

    def test_the_switch_of_3_1_is_still_read(self, monkeypatch):
        monkeypatch.delenv(SWITCH, raising=False)
        monkeypatch.setenv(OLD_SWITCH, "1")  # a no-op now
        assert shell_wanted(_simple())
        monkeypatch.setenv(OLD_SWITCH, "0")
        assert not shell_wanted(_simple())
        monkeypatch.setenv(SWITCH, "1")  # the new one wins
        assert shell_wanted(_simple())

    def test_a_class_attribute_wins_over_the_environment(self, monkeypatch):
        class Chosen(Saga):
            _kernel_shell = False

        monkeypatch.setenv(SWITCH, "1")
        assert not shell_wanted(Chosen(name="x"))
        Chosen._kernel_shell = True
        monkeypatch.setenv(SWITCH, "0")
        assert shell_wanted(Chosen(name="x"))

    async def test_a_supported_saga_runs_on_the_shell(self, shell_runs):
        assert await _simple().run({}, saga_id="s-1") == {"saga_id": "s-1", "a": 1}
        assert shell_runs == ["order"]


class TestRefused:
    """A saga with a feature the shell does not drive yet runs on the 3.x engine."""

    def test_a_replay_is_refused(self):
        engine = ExecutionEngine(_simple())
        engine.adopted = frozenset({"a"})
        assert shell_refusal(engine) == "run_from_snapshot"

    @pytest.mark.parametrize(
        "build",
        [lambda: _simple(region="eu"), lambda: _simple(idempotency_key="k")],
        ids=["region", "idempotency_key"],
    )
    def test_keys_and_regions_run_on_the_shell(self, build):
        assert shell_refusal(ExecutionEngine(build())) is None

    def test_the_step_chart_is_not_refused(self):
        """The kernel writes the step chart's configuration (#1121)."""
        saga = Saga(name="x", config=SagaConfig(use_step_statechart=True))
        assert shell_refusal(ExecutionEngine(saga)) is None

    def test_a_rerun_is_not_refused(self):
        engine = ExecutionEngine(_simple())
        engine.allow_rerun = True
        assert shell_refusal(engine) is None

    def test_hooks_run_on_the_shell(self):
        saga = _simple()
        saga._steps[0].on_success = lambda *a: None
        saga._steps[0].on_exit = lambda *a: None
        engine = ExecutionEngine(saga)
        assert shell_refusal(engine) is None
        assert build_plan(engine, "me").steps[0].hooks == ("on_success", "on_exit")

    async def test_it_falls_back_to_the_engine(self, shell_runs):
        saga = _simple()
        await saga.run({}, saga_id="s-1")
        snapshot = SagaSnapshot.create(
            saga_id=snapshot_saga_id("s-1"), saga_name="order", step_name="a", step_index=1,
            status="completed", context={"a": 1}, completed_steps=["a"], retention_until=None,
        )  # fmt: skip
        assert await _simple().run_from_snapshot(snapshot, saga_id="s-2") == {
            "saga_id": "s-2",
            "a": 1,
        }
        assert shell_runs == ["order"]


class TestThePlan:
    def test_it_resolves_the_settings_now(self):
        config = SagaConfig(saga_log=InMemorySagaLogStore(), failure_strategy="WAIT_ALL")
        saga = _simple(config, retry=RetryPolicy(max_retries=2, base=0.25, max_delay=4.0))
        saga.add_step("b", ok(), depends_on=["a"], pivot=True)
        plan = build_plan(ExecutionEngine(saga), "me")
        a, b = plan.steps
        assert (plan.failure_strategy, plan.participant) == ("wait_all", "me")
        assert (a.retry.max_retries, a.retry.base.total_seconds()) == (2, 0.25)
        assert a.compensation is not None
        assert b.compensation is None
        assert b.pivot
        assert b.depends_on == ("a",)


class TestItsOwnPaths:
    async def test_no_steps_is_a_definition_error(self, shell_runs):
        with pytest.raises(SagaDefinitionError, match="no steps"):
            await Saga(name="empty").run({})

    async def test_a_taken_id_is_refused(self, shell_runs):
        config = SagaConfig(saga_log=InMemorySagaLogStore())
        await _simple(config).run({}, saga_id="s-1")
        with pytest.raises(SagaAlreadyExistsError):
            await _simple(config).run({}, saga_id="s-1")

    async def test_two_tenants_may_run_the_same_saga_id(self, shell_runs):
        """Derived event ids are unique across the log: they count the tenant in."""
        log = InMemorySagaLogStore()
        for tenant in ("acme", "globex"):
            await _simple(SagaConfig(saga_log=log)).run({}, saga_id="s-1", tenant=tenant)
        assert shell_runs == ["order", "order"]

    async def test_the_listeners_hear_the_live_values(self, shell_runs):
        heard: list[tuple[str, object]] = []

        class Listener:
            async def on_step_success(self, saga, step, ctx, result):
                heard.append((step, result))

            async def on_step_failure(self, saga, step, ctx, error):
                heard.append((step, type(error).__name__))

        config = SagaConfig(saga_log=InMemorySagaLogStore(), extra_listeners=[Listener()])
        saga = _simple(config)
        saga.add_step("b", fails(DeclinedError("no")), undo, depends_on=["a"])
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({}, saga_id="s-1")
        assert heard == [("a", {"a": 1}), ("b", "DeclinedError")]
        assert isinstance(raised.value.__cause__, DeclinedError)
        assert saga._context["__a_compensated"] is True


class _Broken(InMemorySagaLogStore):
    async def write(self, batch: Any) -> None:
        if any(e.event_type == "StepExecuted" for e in batch.events):
            msg = "disk full"
            raise OSError(msg)
        await super().write(batch)


class TestAFailedWrite:
    async def test_a_refused_step_record_fails_the_step_and_compensates(self, shell_runs):
        """As 3.x: the step ran, its record failed, so it is undone (#688)."""
        log = _Broken()
        with pytest.raises(SagaFailedError) as raised:
            await _simple(SagaConfig(saga_log=log)).run({}, saga_id="s-1")
        assert isinstance(raised.value.__cause__, SagaPersistenceError)
        assert "StepExecuted" in raised.value.__cause__.phase
        assert raised.value.status == SagaStatus.ROLLED_BACK
        assert (await log.get_transaction("s-1")).status == "rolled_back"

    async def test_a_refused_start_stops_the_run(self, shell_runs):
        class NoStart(InMemorySagaLogStore):
            async def write(self, batch: Any) -> None:
                if any(e.event_type == "SagaStarted" for e in batch.events):
                    msg = "disk full"
                    raise OSError(msg)
                await super().write(batch)

        with pytest.raises(SagaPersistenceError, match="SagaStarted"):
            await _simple(SagaConfig(saga_log=NoStart())).run({}, saga_id="s-1")

    async def test_it_is_logged_when_tolerated(self, shell_runs):
        config = SagaConfig(saga_log=_Broken(), tolerate_persistence_errors=True)
        assert await _simple(config).run({}, saga_id="s-1") == {"saga_id": "s-1", "a": 1}
