"""Decorated steps follow the order they are written in, not the alphabetical order (#1127).

``dir(cls)`` sorts names, so a saga's steps, its levels, its diagram and its trigger list
used to follow the method names. They follow the class body now: a base's steps come
before a subclass's, an overridden step keeps its position, and a mixin's steps come in
reversed MRO order.
"""

from sagaz.core.decorators import Saga, compensate, forward_recovery, step
from sagaz.core.triggers import trigger
from sagaz.core.triggers.registry import TriggerRegistry


def _ids(saga: Saga) -> list[str]:
    return [s.step_id for s in saga.get_steps()]


class Shipping(Saga):
    saga_name = "shipping"

    @step(name="zulu")
    async def zulu(self, ctx):
        return {"by": "base"}

    @step(name="alpha")
    async def alpha(self, ctx):
        return {}

    @step(name="mike", depends_on=["zulu"])
    async def mike(self, ctx):
        return {}


def test_steps_follow_the_class_body():
    assert _ids(Shipping()) == ["zulu", "alpha", "mike"]


def test_a_private_step_keeps_its_place():
    class Private(Saga):
        @step(name="second")
        async def _b(self, ctx):
            return {}

        @step(name="first")
        async def _a(self, ctx):
            return {}

    assert _ids(Private()) == ["second", "first"]


def test_a_level_follows_the_class_body():
    class Fan(Saga):
        @step(name="zulu")
        async def zulu(self, ctx):
            return {}

        @step(name="alpha")
        async def alpha(self, ctx):
            return {}

        @step(name="mike")
        async def mike(self, ctx):
            return {}

        @step(name="end", depends_on=["mike", "zulu"])
        async def end(self, ctx):
            return {}

    levels = [[s.step_id for s in level] for level in Fan().get_execution_order()]

    assert levels == [["zulu", "alpha", "mike"], ["end"]]


async def test_an_override_keeps_its_position_and_a_new_step_comes_last():
    class Express(Shipping):
        @step(name="bravo", depends_on=["mike"])
        async def bravo(self, ctx):
            return {}

        @step(name="zulu")
        async def zulu(self, ctx):
            return {"by": "express"}

    saga = Express()

    assert _ids(saga) == ["zulu", "alpha", "mike", "bravo"]
    assert await saga.get_step("zulu").forward_fn({}) == {"by": "express"}


def test_mixins_follow_the_reversed_mro():
    class Audit(Saga):
        @step(name="zeta")
        async def zeta(self, ctx):
            return {}

    class Billing(Saga):
        @step(name="bill")
        async def bill(self, ctx):
            return {}

    class Both(Billing, Audit):
        @step(name="close")
        async def close(self, ctx):
            return {}

    # MRO: Both, Billing, Audit, Saga; reversed, the furthest base comes first.
    assert _ids(Both()) == ["zeta", "bill", "close"]


def test_a_method_overridden_without_the_decorator_is_not_a_step():
    class Plain(Shipping):
        async def alpha(self, ctx):
            return {}

    assert _ids(Plain()) == ["zulu", "mike"]


def test_compensations_and_recovery_attach_whatever_their_place():
    class Undo(Saga):
        @compensate("zulu")
        async def undo_zulu(self, ctx):
            return None

        @forward_recovery("zulu")
        async def recover_zulu(self, ctx, error):
            return None

        @step(name="zulu")
        async def zulu(self, ctx):
            return {}

        @step(name="alpha")
        async def alpha(self, ctx):
            return {}

    saga = Undo()

    assert _ids(saga) == ["zulu", "alpha"]
    assert saga.get_step("zulu").compensation_fn is not None
    assert "zulu" in saga._forward_recovery_handlers


def test_triggers_register_in_the_class_body_order():
    TriggerRegistry.clear()
    try:

        class Triggered(Saga):
            @trigger(source="order-source-1127", idempotency_key="id")
            def zulu(self, event):
                return {}

            @trigger(source="order-source-1127", idempotency_key="id")
            def alpha(self, event):
                return {}

        names = [t.method_name for t in TriggerRegistry.get_triggers("order-source-1127")]
        assert names == ["zulu", "alpha"]
        assert Triggered.saga_name is None
    finally:
        TriggerRegistry.clear()
