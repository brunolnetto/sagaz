"""Webhook status reads the outcome of sagas another process ran from the saga log (#630).

Since 3.0 saga storage keeps the webhook records, not the sagas: a saga's state is on the
saga log only. A replica (or a restarted process) asked for a webhook's status, whose
listener did not see the sagas run, reads their outcomes from the configured saga log.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sagaz.core.config import SagaConfig
from sagaz.core.decorators import Saga, step
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import (
    Activity,
    Coordination,
    InMemorySagaLogStore,
    LogWrite,
    Transaction,
)
from sagaz.integrations import webhook_status as ws


@pytest.fixture(autouse=True)
def _clean_fallback():
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()
    yield
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()


@pytest.fixture
def log():
    store = InMemorySagaLogStore()
    config = SimpleNamespace(storage=InMemorySagaStorage(), saga_log=store, _listeners=[])
    with patch("sagaz.core.config.get_config", return_value=config):
        yield store


def _restart() -> None:
    """Forget everything this process holds, as another replica would."""
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()


async def _trigger(correlation_id: str, saga_ids: list[str]) -> None:
    await ws.webhook_accepted(correlation_id, "orders")
    with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=saga_ids)):
        await ws.process_webhook(correlation_id, "orders", {})


async def _status(correlation_id: str) -> dict:
    record = await ws.load_webhook_status(correlation_id)
    return ws.build_status_response(record, correlation_id, "orders")


async def _put(log, saga_id: str, status: str, error: str | None = None) -> None:
    t = Transaction(saga_id, "OrderSaga", Coordination.ORCHESTRATED, status=status)
    failed = [Activity(saga_id, "charge", "orchestrator", "charge", status="failed", error=error)]
    await log.write(LogWrite(transaction=t, activities=failed if error else []))


async def test_a_saga_completed_by_another_process_reads_completed(log):
    await _trigger("c-1", ["s-1"])
    await _put(log, "s-1", "completed")
    _restart()

    body = await _status("c-1")

    assert body["status"] == "completed"
    assert body["saga_statuses"] == {"s-1": "completed"}


async def test_a_failed_saga_reads_failed_with_its_error(log):
    await _trigger("c-2", ["s-2"])
    await _put(log, "s-2", "rolled_back", error="ValueError: card declined")
    _restart()

    body = await _status("c-2")

    assert body["status"] == "failed"
    assert body["saga_errors"] == {"s-2": "ValueError: card declined"}


async def test_a_running_saga_stays_triggered(log):
    await _trigger("c-3", ["s-3"])
    await _put(log, "s-3", "executing")
    _restart()

    assert (await _status("c-3"))["status"] == "triggered"


async def test_the_listener_outcome_is_used_without_reading_the_log(log):
    await _trigger("c-4", ["s-4"])
    await ws._WebhookStatusListener().on_saga_complete("OrderSaga", "s-4", {})
    with patch.object(log, "get_transaction", side_effect=AssertionError("read")):
        assert (await _status("c-4"))["status"] == "completed"


async def test_a_log_that_fails_leaves_the_status_triggered(log):
    await _trigger("c-5", ["s-5"])
    _restart()
    with patch.object(log, "get_transaction", side_effect=RuntimeError("db down")):
        assert (await _status("c-5"))["status"] == "triggered"


class Charge(Saga):
    saga_name = "webhook_log_charge"

    @step("charge")
    async def charge(self, ctx):
        msg = "card declined"
        raise ValueError(msg)


async def test_a_real_run_on_a_saga_log_url(tmp_path, monkeypatch):
    from sagaz.core.storage.event_store import recorder

    logs: dict = {}
    monkeypatch.setattr(recorder, "_logs_by_url", logs)
    url = f"sqlite://{tmp_path / 'log.db'}"
    config = SagaConfig(storage=InMemorySagaStorage(), saga_log=url, metrics=False, logging=False)
    try:
        with patch("sagaz.core.config.get_config", return_value=config):
            await _trigger("c-6", ["s-6"])
            _restart()
            with pytest.raises(Exception, match="card declined"):
                await Charge(config=config).run({}, saga_id="s-6")

            body = await _status("c-6")
    finally:
        for store in logs.values():  # the run and the status read share one store
            await store.close()

    assert body["status"] == "failed"
    assert "card declined" in body["saga_errors"]["s-6"]


async def test_cleanup_keeps_the_record_of_a_saga_running_on_the_log(log):
    await _trigger("c-7", ["s-7"])
    await _put(log, "s-7", "executing")
    assert await ws.cleanup_webhook_status(older_than=timedelta(seconds=-60)) == 0

    await _put(log, "s-8", "completed")
    await _trigger("c-8", ["s-8"])
    assert await ws.cleanup_webhook_status(older_than=timedelta(seconds=-60)) == 1
