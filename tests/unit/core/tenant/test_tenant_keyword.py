"""One keyword for the tenant, ``tenant=`` (#572); the pre-2.6.0 ones are gone in 3.0 (#694)."""

from __future__ import annotations

import pytest

from sagaz.core.tenant import TenantContext
from tests.unit.core.tenant.test_tenant_execution import ProbeSaga


async def test_saga_run_takes_tenant_only():
    assert (await ProbeSaga().run({}, tenant="acme"))["tenant_id"] == "acme"
    with pytest.raises(TypeError, match="tenant_context"):
        await ProbeSaga().run({}, tenant_context="globex")


def test_saga_orchestrator_takes_tenant_only():
    from sagaz.core.execution.orchestrator import SagaOrchestrator

    assert SagaOrchestrator(tenant="acme").tenant.tenant_id == "acme"
    assert SagaOrchestrator(tenant=TenantContext("acme")).tenant.tenant_id == "acme"
    with pytest.raises(TypeError, match="tenant_id"):
        SagaOrchestrator(tenant_id="acme")


async def test_begin_takes_tenant_as_an_id_or_a_context_only():
    from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, EventBus

    engine = ChoreographyEngine(EventBus())

    class Orders(ChoreographedSaga):
        name = "orders"

    orders = Orders()
    engine.register(orders)
    await engine.start()
    try:
        assert (await orders.begin("order.created", tenant="acme")).tenant_id == "acme"
        context = TenantContext("globex")
        assert (await orders.begin("order.created", tenant=context)).tenant_id == "globex"
        with pytest.raises(TypeError, match="tenant_id"):
            await orders.begin("order.created", tenant_id="initech")
    finally:
        await engine.stop()
