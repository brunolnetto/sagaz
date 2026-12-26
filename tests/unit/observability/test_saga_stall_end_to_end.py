"""A saga left ``executing`` on the saga log shows in the stalled-saga gauges (#630).

The process running it dies in a step: nothing more is written, and after ``stall_after``
the monitor reads it from the log as stalled. Since 3.0 the log is the only record of a
saga's state, so this is the case the gauges and ``SagaStuckExecution`` are for.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("prometheus_client")

from prometheus_client import REGISTRY

from sagaz.core.config import SagaConfig
from sagaz.core.decorators import Saga, step
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.observability.monitoring import SagaStallMonitor


class ProcessDied(BaseException):
    """The process dies: the engine neither handles it nor compensates."""


class Shipping(Saga):
    saga_name = "stall_e2e_shipping"

    @step("reserve")
    async def reserve(self, ctx):
        return {"reserved": True}

    @step("ship", depends_on=["reserve"])
    async def ship(self, ctx):
        raise ProcessDied


def gauge(name: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"saga_name": Shipping.saga_name, "status": "executing"})


async def test_a_saga_left_executing_shows_after_stall_after(tmp_path):
    url = f"sqlite://{tmp_path / 'log.db'}"
    log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    saga = Shipping(config=SagaConfig(saga_log=log, metrics=False, logging=False))
    with pytest.raises(ProcessDied):
        await saga.run({}, saga_id="ship-1")
    await log.close()

    # Another process (the monitor's), reading the same log by its URL.
    monitor = SagaStallMonitor(url, stall_after=1)
    await monitor.poll()
    assert gauge("sagaz_saga_stalled") == 0  # it wrote a moment ago

    await asyncio.sleep(1.1)
    await monitor.poll()
    assert gauge("sagaz_saga_stalled") == 1
    assert gauge("sagaz_saga_max_idle_seconds") >= 1
    await monitor.stop()
    assert gauge("sagaz_saga_stalled") is None
