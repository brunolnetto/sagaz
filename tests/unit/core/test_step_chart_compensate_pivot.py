"""On the step chart, ``COMPENSATE_PIVOT`` undoes a reached pivot and its ancestors (#1138).

The pivot's region and its tainted ancestors' regions compensate once forward recovery
answers ``COMPENSATE_PIVOT``; the saga rolls back as it does without the chart.
"""

from __future__ import annotations

import pytest

from sagaz import RecoveryAction, Saga, SagaFailedError, SagaStatus, action, compensate
from sagaz import forward_recovery as recovery
from sagaz.core.config import SagaConfig


def order(undone: list[str], chart: bool) -> Saga:
    """reserve -> charge (pivot) -> ship; ship fails and recovery compensates the pivot."""

    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx):
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx):
            undone.append("reserve")

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx):
            return {"charged": True}

        @compensate("charge")
        async def refund(self, ctx):
            undone.append("charge")

        @action("ship", depends_on=["charge"])
        async def ship(self, ctx):
            msg = "no truck"
            raise RuntimeError(msg)

        @compensate("ship")
        async def unship(self, ctx):
            undone.append("ship")

        @recovery("ship")
        async def recover_ship(self, ctx, error):
            return RecoveryAction.COMPENSATE_PIVOT

    config = SagaConfig(metrics=False, logging=False, default_max_retries=0)
    return Order(config=config, use_step_statechart=chart)


@pytest.mark.parametrize("chart", [False, True], ids=["plain", "chart"])
async def test_compensate_pivot_rolls_back_the_pivot_and_its_tainted_ancestor(chart):
    undone: list[str] = []
    with pytest.raises(SagaFailedError) as raised:
        await order(undone, chart).run({})
    assert raised.value.status == SagaStatus.ROLLED_BACK
    assert undone == ["charge", "reserve"]  # the pivot, then the ancestor it tainted
