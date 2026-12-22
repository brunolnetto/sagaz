"""The topology demonstrations' shared helpers, and their discovery (#865).

The demonstrations themselves run against live templates in CI (deployment-templates and
lakehouse workflows); here, what does not need a service.
"""

from __future__ import annotations

import importlib

import pytest

from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.demonstrations._discovery import discover_demos_by_domain
from sagaz.demonstrations.topologies import _template

DEMOS = {
    "outbox_redis": "outbox",
    "outbox_kafka": "kafka",
    "outbox_rabbitmq": "rabbitmq",
    "cdc_debezium": "cdc",
    "cdc_pg_logical": "cdc_pg_logical",
    "multi_region_checkout": "multi_region",
    "choreography_redis": "choreography",
    "choreography_kafka": "choreography_kafka",
    "choreography_rabbitmq": "choreography_rabbitmq",
    "choreography_redpanda": "choreography_redpanda",
    "lakehouse_export": "lakehouse",
}


def test_each_demonstration_is_discovered():
    assert set(discover_demos_by_domain()["topologies"]) == set(DEMOS)


@pytest.mark.parametrize(("demo", "template"), sorted(DEMOS.items()))
def test_each_names_an_existing_template_and_the_reference(demo, template):
    module = importlib.import_module(f"sagaz.demonstrations.topologies.{demo}.main")
    doc = module.__doc__ or ""
    assert f"sagaz/deployment/resources/local/{template}/" in doc
    assert "docs/infrastructure/topologies.md" in doc
    assert (_template.TEMPLATES / template / "docker-compose.yaml").exists()
    assert callable(module.main)


def test_the_multi_region_demo_loads_the_templates_saga():
    from sagaz.demonstrations.topologies.multi_region_checkout.main import checkout_module

    assert checkout_module().CheckoutSaga.__name__ == "CheckoutSaga"


async def test_one_order_completes_and_one_compensates(capsys):
    log = InMemorySagaLogStore()
    config = _template.quiet(storage_layout="unified", saga_log=log, publish=_template.PUBLICATION)
    completed, compensated = await _template.run_orders(config, _template.unique("t"))
    assert (await log.get_transaction(completed)).status == "completed"
    assert (await log.get_transaction(compensated)).status == "rolled_back"
    assert "compensates" in capsys.readouterr().out


async def test_eventually_retries_until_a_result_and_times_out():
    calls: list[int] = []

    async def probe() -> int | None:
        calls.append(1)
        if len(calls) == 1:
            msg = "not yet"
            raise RuntimeError(msg)
        return 7

    assert await _template.eventually(probe, "a value", timeout=5) == 7

    async def never() -> None:
        return None

    with pytest.raises(TimeoutError, match="something"):
        await _template.eventually(never, "something", timeout=0)


def test_check_and_topics(capsys):
    _template.check(True, "fine")
    with pytest.raises(AssertionError, match="broken"):
        _template.check(False, "broken")
    _template.check_topics({"x-ok": "order.placed", "y-declined": "order.cancelled"})
    with pytest.raises(AssertionError):
        _template.check_topics({"x-ok": "order.cancelled"})
    _template.intro("Title", "outbox", "PostgreSQL")
    out = capsys.readouterr().out
    assert "ok: fine" in out
    assert "local/outbox/" in out
