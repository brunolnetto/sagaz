"""Webhook status tracking reads from saga storage (#946).

With saga storage configured, the record of a webhook (its status and the ids of the
sagas it triggered) is kept in that storage and each saga's status is read live from it,
so the status survives a restart and is shared by every process using the storage.
Without storage, the in-process fallback is bounded.
"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.types import SagaStatus
from sagaz.integrations import webhook_status as ws


@pytest.fixture(autouse=True)
def _clean_fallback():
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()
    yield
    ws.configure_webhook_status(max_entries=ws.DEFAULT_MAX_TRACKED_WEBHOOKS)
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()


@pytest.fixture
def storage():
    store = InMemorySagaStorage()
    config = SimpleNamespace(storage=store, listeners=[], _listeners=[])
    with patch("sagaz.core.config.get_config", return_value=config):
        yield store


@pytest.fixture
def no_storage():
    config = SimpleNamespace(storage=None, listeners=[], _listeners=[])
    with patch("sagaz.core.config.get_config", return_value=config):
        yield


def _restart() -> None:
    """Forget everything this process holds, as a new process (or replica) would."""
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()


async def _trigger(correlation_id: str, saga_ids: list[str], source: str = "orders") -> None:
    await ws.webhook_accepted(correlation_id, source)
    with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=saga_ids)):
        await ws.process_webhook(correlation_id, source, {})


class TestStatusFromStorage:
    async def test_status_survives_a_restart(self, storage):
        await _trigger("c-1", ["s-1"])
        await storage.save_saga_state("s-1", "OrderSaga", SagaStatus.COMPLETED, [], {})
        _restart()

        record = await ws.load_webhook_status("c-1")

        assert record is not None
        assert record["status"] == "triggered"
        assert record["saga_ids"] == ["s-1"]
        assert record["saga_statuses"] == {"s-1": "completed"}
        body = ws.build_status_response(record, "c-1", "orders")
        assert body["status"] == "completed"

    async def test_saga_status_is_read_live(self, storage):
        await _trigger("c-2", ["s-2"])
        await storage.save_saga_state("s-2", "OrderSaga", SagaStatus.EXECUTING, [], {})
        first = ws.build_status_response(await ws.load_webhook_status("c-2"), "c-2", "orders")
        assert first["status"] == "triggered"

        steps = [{"name": "charge", "status": "failed", "error": "card declined"}]
        await storage.save_saga_state("s-2", "OrderSaga", SagaStatus.ROLLED_BACK, steps, {})
        _restart()
        second = ws.build_status_response(await ws.load_webhook_status("c-2"), "c-2", "orders")

        assert second["status"] == "failed"
        assert second["saga_statuses"] == {"s-2": "failed"}
        assert second["saga_errors"] == {"s-2": "card declined"}

    async def test_fire_error_is_stored(self, storage):
        await ws.webhook_accepted("c-3", "orders")
        with patch("sagaz.core.triggers.fire_event", new=AsyncMock(side_effect=RuntimeError("x"))):
            await ws.process_webhook("c-3", "orders", {})
        _restart()

        record = await ws.load_webhook_status("c-3")

        assert record is not None
        assert record["status"] == "failed"
        assert record["error"] == "x"

    async def test_queued_record_is_visible_before_processing(self, storage):
        await ws.webhook_accepted("c-4", "orders")
        _restart()

        record = await ws.load_webhook_status("c-4")

        assert record == {"status": "queued", "saga_ids": [], "source": "orders"}

    async def test_record_is_a_reserved_saga_record(self, storage):
        await _trigger("c-5", ["s-5"])

        sagas = await storage.list_sagas(saga_name=ws.WEBHOOK_RECORD_SAGA_NAME)

        assert [s["saga_id"] for s in sagas] == [f"{ws.WEBHOOK_RECORD_SAGA_NAME}:c-5"]
        assert ws.WEBHOOK_RECORD_SAGA_NAME.startswith("__sagaz_")

    async def test_unknown_correlation_id_is_none(self, storage):
        assert await ws.load_webhook_status("missing") is None

    async def test_storage_errors_fall_back_to_the_process(self):
        broken = AsyncMock()
        broken.save_saga_state = AsyncMock(side_effect=RuntimeError("db down"))
        broken.load_saga_state = AsyncMock(side_effect=RuntimeError("db down"))
        config = SimpleNamespace(storage=broken, listeners=[], _listeners=[])
        with patch("sagaz.core.config.get_config", return_value=config):
            await _trigger("c-6", ["s-6"])
            record = await ws.load_webhook_status("c-6")

        assert record is not None
        assert record["status"] == "triggered"
        assert record["saga_ids"] == ["s-6"]


class TestSQLiteStorage:
    async def test_a_second_process_reads_the_status(self, tmp_path):
        pytest.importorskip("aiosqlite")
        from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

        path = str(tmp_path / "sagas.db")
        async with SQLiteSagaStorage(path) as first:
            with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=first)):
                await _trigger("c-sql", ["s-sql"])
            await first.save_saga_state("s-sql", "OrderSaga", SagaStatus.COMPLETED, [], {})
        _restart()

        async with SQLiteSagaStorage(path) as second:
            with patch(
                "sagaz.core.config.get_config", return_value=SimpleNamespace(storage=second)
            ):
                record = await ws.load_webhook_status("c-sql")

        assert record is not None
        assert record["saga_ids"] == ["s-sql"]
        assert record["saga_statuses"] == {"s-sql": "completed"}


class TestBoundedFallback:
    async def test_oldest_correlation_id_is_evicted(self, no_storage):
        ws.configure_webhook_status(max_entries=2)
        await _trigger("a", ["sa"])
        await _trigger("b", ["sb"])
        await _trigger("c", ["sc"])

        assert ws.get_webhook_status("a") is None
        assert await ws.load_webhook_status("a") is None
        assert ws.get_webhook_status("b") is not None
        assert ws.get_webhook_status("c") is not None
        assert "sa" not in ws._saga_to_webhook
        assert ws._saga_to_webhook["sc"] == "c"

    async def test_shrinking_the_capacity_evicts(self, no_storage):
        for cid in ("a", "b", "c"):
            await ws.webhook_accepted(cid, "orders")

        ws.configure_webhook_status(max_entries=1)

        assert list(ws._webhook_tracking) == ["c"]

    def test_capacity_must_be_positive(self):
        with pytest.raises(ValueError, match="max_entries"):
            ws.configure_webhook_status(max_entries=0)

    def test_default_capacity(self):
        assert ws._webhook_tracking.max_entries == ws.DEFAULT_MAX_TRACKED_WEBHOOKS

    async def test_listener_outcomes_without_storage(self, no_storage):
        await _trigger("c-7", ["s-7", "s-8"])
        listener = ws._WebhookStatusListener()
        await listener.on_saga_complete("OrderSaga", "s-7", {})
        await listener.on_saga_failed("OrderSaga", "s-8", {}, RuntimeError("boom"))

        body = ws.build_status_response(await ws.load_webhook_status("c-7"), "c-7", "orders")

        assert body["status"] == "completed_with_failures"
        assert body["saga_errors"] == {"s-8": "boom"}


# ---------------------------------------------------------------------------
# Each framework's status endpoint
# ---------------------------------------------------------------------------


async def _seed(storage: InMemorySagaStorage) -> None:
    await _trigger("seeded", ["s-9"])
    await storage.save_saga_state("s-9", "OrderSaga", SagaStatus.COMPLETED, [], {})
    _restart()


class TestFastAPIEndpoint:
    @pytest.fixture
    def apps(self):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi import FastAPI

        from sagaz.integrations.fastapi import create_webhook_router

        made = []
        for _ in range(2):
            app = FastAPI()
            app.include_router(create_webhook_router("/webhooks"))
            made.append(app)
        return made

    async def _request(self, app, method, path, **kwargs):
        import httpx
        from httpx._transports.asgi import ASGITransport

        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    async def test_two_app_instances_share_the_status(self, storage, apps):
        app_a, app_b = apps
        with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=["s-10"])):
            posted = await self._request(app_a, "POST", "/webhooks/orders", json={})
        assert posted.status_code == 202
        cid = posted.json()["correlation_id"]
        await storage.save_saga_state("s-10", "OrderSaga", SagaStatus.COMPLETED, [], {})
        _restart()

        response = await self._request(app_b, "GET", f"/webhooks/orders/status/{cid}")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "completed"
        assert body["saga_ids"] == ["s-10"]
        assert body["saga_statuses"] == {"s-10": "completed"}

    async def test_unknown_correlation_id_is_404(self, storage, apps):
        response = await self._request(apps[0], "GET", "/webhooks/orders/status/nope")

        assert response.status_code == 404
        assert response.json() == {
            "correlation_id": "nope",
            "source": "orders",
            "status": "not_found",
            "message": "No webhook event found with this correlation ID",
        }


class TestFlaskEndpoint:
    @pytest.fixture
    def client(self):
        pytest.importorskip("flask")
        from flask import Flask

        from sagaz.integrations.flask import SagaFlask

        app = Flask(__name__)
        SagaFlask(app).register_webhook_blueprint("/webhooks")
        return app.test_client()

    def test_status_read_from_storage(self, storage, client):
        asyncio.run(_seed(storage))

        response = client.get("/webhooks/orders/status/seeded")

        assert response.status_code == 200
        body = response.get_json()
        assert body["status"] == "completed"
        assert body["saga_statuses"] == {"s-9": "completed"}

    def test_accepted_record_is_stored_before_202(self, storage, client):
        with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=[])):
            posted = client.post("/webhooks/orders", json={}, headers={"X-Correlation-ID": "f-1"})
        assert posted.status_code == 202

        stored = asyncio.run(storage.load_saga_state(f"{ws.WEBHOOK_RECORD_SAGA_NAME}:f-1"))

        assert stored is not None
        assert stored["context"]["source"] == "orders"

    def test_unknown_correlation_id_is_404(self, storage, client):
        response = client.get("/webhooks/orders/status/nope")

        assert response.status_code == 404
        assert response.get_json()["status"] == "not_found"


class TestDjangoEndpoint:
    @pytest.fixture
    def factory(self):
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.django_test_settings")
        django = pytest.importorskip("django")
        django.setup()
        from django.test import RequestFactory

        return RequestFactory()

    def test_status_read_from_storage(self, storage, factory):
        import json

        from sagaz.integrations.django import sagaz_webhook_status_view

        asyncio.run(_seed(storage))

        response = sagaz_webhook_status_view(factory.get("/"), "orders", "seeded")

        assert response.status_code == 200
        body = json.loads(response.content)
        assert body["status"] == "completed"
        assert body["saga_statuses"] == {"s-9": "completed"}

    def test_accepted_record_is_stored_before_202(self, storage, factory):
        from sagaz.integrations.django import sagaz_webhook_view

        request = factory.post(
            "/", data="{}", content_type="application/json", HTTP_X_CORRELATION_ID="d-1"
        )
        with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=[])):
            response = sagaz_webhook_view(request, "orders")
        assert response.status_code == 202

        stored = asyncio.run(storage.load_saga_state(f"{ws.WEBHOOK_RECORD_SAGA_NAME}:d-1"))

        assert stored is not None

    def test_unknown_correlation_id_is_404(self, storage, factory):
        from sagaz.integrations.django import sagaz_webhook_status_view

        response = sagaz_webhook_status_view(factory.get("/"), "orders", "nope")

        assert response.status_code == 404
