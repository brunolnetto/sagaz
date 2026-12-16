"""Retention of the webhook status records kept in saga storage (#957).

``cleanup_webhook_status`` deletes the reserved ``__sagaz_webhooks__:<cid>`` records last
updated before the cutoff once their webhook is finished: firing failed, it triggered no
saga, or every saga it triggered is finished (or gone). Run against each unit-testable
backend: it only lists, loads and deletes saga records.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.types import SagaStatus
from sagaz.integrations import webhook_status as ws

#: A cutoff in the future: every record counts as old.
_FUTURE = timedelta(seconds=-60)


@pytest.fixture(autouse=True)
def _clean_fallback():
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()
    yield
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()


@pytest.fixture(params=["memory", "sqlite"])
async def storage(request, tmp_path) -> AsyncIterator[object]:
    if request.param == "memory":
        store: object = InMemorySagaStorage()
        with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=store)):
            yield store
        return
    pytest.importorskip("aiosqlite")
    from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

    async with SQLiteSagaStorage(str(tmp_path / "sagas.db")) as store:
        with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=store)):
            yield store


async def _trigger(correlation_id: str, saga_ids: list[str]) -> None:
    await ws.webhook_accepted(correlation_id, "orders")
    with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=saga_ids)):
        await ws.process_webhook(correlation_id, "orders", {})


async def _record_ids(storage) -> set[str]:
    sagas = await storage.list_sagas(saga_name=ws.WEBHOOK_RECORD_SAGA_NAME)
    return {s["saga_id"] for s in sagas if s["saga_name"] == ws.WEBHOOK_RECORD_SAGA_NAME}


def _rid(correlation_id: str) -> str:
    return f"{ws.WEBHOOK_RECORD_SAGA_NAME}:{correlation_id}"


async def test_finished_old_records_are_deleted(storage):
    await _trigger("done", ["s-done"])
    await storage.save_saga_state("s-done", "OrderSaga", SagaStatus.COMPLETED, [], {})
    await _trigger("rolled", ["s-rolled"])
    await storage.save_saga_state("s-rolled", "OrderSaga", SagaStatus.ROLLED_BACK, [], {})
    await _trigger("none", [])
    await ws.webhook_accepted("err", "orders")
    with patch("sagaz.core.triggers.fire_event", new=AsyncMock(side_effect=RuntimeError("x"))):
        await ws.process_webhook("err", "orders", {})
    await _trigger("gone", ["s-deleted-by-cleanup"])

    deleted = await ws.cleanup_webhook_status(older_than=_FUTURE)

    assert deleted == 5
    assert await _record_ids(storage) == set()
    assert await ws.load_webhook_status("done") is None
    assert await storage.load_saga_state("s-done") is not None


async def test_running_sagas_keep_their_record(storage):
    await _trigger("running", ["s-ok", "s-running"])
    await storage.save_saga_state("s-ok", "OrderSaga", SagaStatus.COMPLETED, [], {})
    await storage.save_saga_state("s-running", "OrderSaga", SagaStatus.EXECUTING, [], {})

    assert await ws.cleanup_webhook_status(older_than=_FUTURE) == 0
    assert await _record_ids(storage) == {_rid("running")}


async def test_recent_records_are_kept(storage):
    await _trigger("recent", [])

    assert await ws.cleanup_webhook_status(older_than=timedelta(hours=1)) == 0
    cutoff = datetime.now(UTC) - timedelta(hours=1)
    assert await ws.cleanup_webhook_status(storage, older_than=cutoff) == 0
    assert await _record_ids(storage) == {_rid("recent")}


async def test_other_records_are_left_alone(storage):
    await storage.save_saga_state("s-1", "OrderSaga", SagaStatus.COMPLETED, [], {})
    await storage.save_saga_state(
        "__sagaz_tenants__:x", "__sagaz_tenants__", SagaStatus.COMPLETED, [], {}
    )

    assert await ws.cleanup_webhook_status(older_than=_FUTURE) == 0
    assert await storage.load_saga_state("s-1") is not None


async def test_explicit_storage_argument():
    store = InMemorySagaStorage()
    with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=store)):
        await _trigger("explicit", [])
    with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=None)):
        assert await ws.cleanup_webhook_status(older_than=_FUTURE) == 0
        assert await ws.cleanup_webhook_status(store, older_than=_FUTURE) == 1


async def test_many_records_are_paged():
    store = InMemorySagaStorage()
    with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=store)):
        for i in range(7):
            await _trigger(f"c-{i}", [])
        with patch("sagaz.integrations._webhook_retention._PAGE_SIZE", 3):
            assert await ws.cleanup_webhook_status(older_than=_FUTURE) == 7
