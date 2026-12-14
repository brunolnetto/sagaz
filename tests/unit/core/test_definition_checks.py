"""A saga definition is checked where it is written, not when it runs (#660, #729)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from sagaz import Saga, SagaConfig, action, compensate, forward_recovery
from sagaz.core.exceptions import SagaDefinitionError, SagaFailedError


def quiet() -> SagaConfig:
    return SagaConfig(metrics=False, logging=False, default_max_retries=0)


async def noop(ctx):
    return None


class TestDecoratedSteps:
    def test_a_step_needs_a_name(self):
        with pytest.raises(SagaDefinitionError, match="a step's name must be a non-empty string"):

            class S(Saga):
                @action("")
                async def a(self, ctx): ...

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"timeout_seconds": -1}, "timeout_seconds must be a number > 0"),
            ({"timeout_seconds": 0}, "timeout_seconds must be a number > 0"),
            ({"max_retries": -2}, "max_retries must be an integer >= 0"),
            ({"max_retries": True}, "max_retries must be an integer >= 0"),
            ({"depends_on": "reserve"}, r"depends_on must be a list of strings.*\['reserve'\]"),
        ],
    )
    def test_numbers_and_lists_are_checked(self, kwargs, message):
        with pytest.raises(SagaDefinitionError, match=message):

            class S(Saga):
                @action("a", **kwargs)
                async def a(self, ctx): ...

    def test_an_unknown_dependency_is_refused_when_the_saga_is_created(self):
        class S(Saga):
            @action("charge", depends_on=["reserv"])
            async def charge(self, ctx): ...

        with pytest.raises(SagaDefinitionError, match="unknown step"):
            S(config=quiet())

    def test_forward_recovery_for_no_step_is_refused(self):
        class S(Saga):
            @action("charge")
            async def charge(self, ctx): ...

            @forward_recovery("chrage")
            async def recover(self, ctx, error): ...

        with pytest.raises(SagaDefinitionError, match=r"@forward_recovery\('chrage'\)"):
            S(config=quiet())

    @pytest.mark.parametrize(
        ("attribute", "value", "message"),
        [
            ("deadline", "soon", "deadline must be a positive number"),
            ("retry_backoff_base", "fast", "retry_backoff_base must be a number >= 0"),
            ("retry_backoff_base", -1, "retry_backoff_base must be a number >= 0"),
        ],
    )
    def test_class_attributes_are_checked_when_the_saga_is_created(self, attribute, value, message):
        class S(Saga):
            @action("a")
            async def a(self, ctx): ...

        setattr(S, attribute, value)
        with pytest.raises(SagaDefinitionError, match=message):
            S(config=quiet())

    def test_valid_values_still_work(self):
        class S(Saga):
            deadline = timedelta(seconds=30)
            retry_backoff_base = 0

            @action("reserve", max_retries=0, timeout_seconds=1.5)
            async def reserve(self, ctx): ...

            @action("charge", depends_on=("reserve",))  # any iterable of names
            async def charge(self, ctx): ...

        assert {s.step_id for s in S(config=quiet()).get_steps()} == {"reserve", "charge"}


class TestAddStep:
    @pytest.mark.parametrize(
        ("args", "kwargs", "message"),
        [
            (("", noop), {}, "a step's name must be a non-empty string"),
            (("a", "not callable"), {}, "action must be callable"),
            (("a", noop, "nope"), {}, "compensation must be callable"),
            (("a", noop), {"depends_on": "reserve"}, "depends_on must be a list of strings"),
            (("a", noop), {"max_retries": -1}, "max_retries must be an integer >= 0"),
            (("a", noop), {"timeout_seconds": -1}, "timeout_seconds must be a number > 0"),
        ],
    )
    def test_arguments_are_checked_when_the_step_is_added(self, args, kwargs, message):
        with pytest.raises(SagaDefinitionError, match=message):
            Saga(name="s", config=quiet()).add_step(*args, **kwargs)


class TestRunInputs:
    @pytest.mark.parametrize("saga_id", ["", 12345])
    async def test_a_saga_id_is_a_non_empty_string(self, saga_id):
        saga = Saga(name="s", config=quiet()).add_step("a", noop)
        with pytest.raises(ValueError, match="saga_id must be a non-empty string"):
            await saga.run({}, saga_id=saga_id)

    async def test_a_step_returning_a_non_dict_fails_and_is_compensated(self):
        undone = []

        async def charge(ctx):
            return ["charged", 42]

        async def refund(ctx):
            undone.append("charge")

        saga = Saga(name="s", config=quiet()).add_step("charge", charge, refund)
        with pytest.raises(SagaFailedError) as failed:
            await saga.run({})
        assert isinstance(failed.value.__cause__, SagaDefinitionError)
        assert "returned a list" in str(failed.value.__cause__)
        assert undone == ["charge"]  # it ran: its effect is undone

    async def test_a_step_cannot_replace_the_runs_own_keys(self):
        async def hijack(ctx):
            return {"saga_id": "hijacked", "tenant_id": "other"}

        saga = Saga(name="s", config=quiet()).add_step("a", hijack)
        with pytest.raises(SagaFailedError) as failed:
            await saga.run({}, saga_id="s-1")
        assert "belong to the run" in str(failed.value.__cause__)

    async def test_returning_the_context_unchanged_or_nothing_still_works(self):
        class S(Saga):
            @action("echo")
            async def echo(self, ctx):
                return dict(ctx)  # saga_id and tenant_id included, unchanged

            @action("nothing", depends_on=["echo"])
            async def nothing(self, ctx):
                return None

            @compensate("echo")
            async def undo(self, ctx): ...

        result = await S(config=quiet()).run({"k": 1}, saga_id="s-1")
        assert result["saga_id"] == "s-1"
        assert result["k"] == 1
