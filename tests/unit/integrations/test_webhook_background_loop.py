"""Sagas triggered through the Flask and Django webhooks run to completion (#957).

Both frameworks are synchronous: the webhook answers 202 and the sagas the event
triggers run on the integration's long-lived event loop thread, so they finish after
the response. The correlation id of the webhook is visible to the saga's steps.
"""

import asyncio
import json
import os
import threading
import time

import pytest

from sagaz import Saga, action
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.triggers import trigger
from sagaz.core.triggers.registry import TriggerRegistry
from sagaz.integrations import _webhook_loop
from sagaz.integrations import webhook_status as ws
from sagaz.integrations._base import SagaContextManager

seen: dict[str, object] = {}


@pytest.fixture(autouse=True)
def _registry():
    TriggerRegistry.clear()
    ws._webhook_tracking.clear()
    ws._saga_to_webhook.clear()
    seen.clear()

    class SlowOrderSaga(Saga):
        saga_name = "slow-order"

        @trigger(source="slow_orders")
        def on_order(self, payload):
            return {"order_id": payload.get("order_id")}

        @action("charge")
        async def charge(self, ctx):
            await asyncio.sleep(0.2)
            seen["correlation_id"] = SagaContextManager.get("correlation_id")
            seen["thread"] = threading.current_thread().name
            return {"charged": True}

    yield
    TriggerRegistry.clear()


@pytest.fixture
def storage():
    from sagaz import SagaConfig
    from sagaz.core.config import configure, get_config

    previous = get_config()
    store = InMemorySagaStorage()
    configure(SagaConfig(storage=store))
    yield store
    configure(previous)


def _poll(get_status, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    body: dict = {}
    while time.monotonic() < deadline:
        body = get_status()
        if body.get("status") == "completed":
            return body
        time.sleep(0.05)
    return body


class TestFlask:
    def test_triggered_saga_completes_after_202(self, storage):
        pytest.importorskip("flask")
        from flask import Flask

        from sagaz.integrations.flask import SagaFlask

        app = Flask(__name__)
        SagaFlask(app).register_webhook_blueprint("/webhooks")
        client = app.test_client()

        posted = client.post(
            "/webhooks/slow_orders", json={"order_id": "o-1"}, headers={"X-Correlation-ID": "f-9"}
        )
        assert posted.status_code == 202
        assert "correlation_id" not in seen  # answered before the saga finished

        body = _poll(lambda: client.get("/webhooks/slow_orders/status/f-9").get_json())

        assert body["status"] == "completed"
        assert seen["correlation_id"] == "f-9"
        assert seen["thread"] == _webhook_loop.THREAD_NAME


class TestDjango:
    def test_triggered_saga_completes_after_202(self, storage):
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.django_test_settings")
        django = pytest.importorskip("django")
        django.setup()
        from django.test import RequestFactory

        from sagaz.integrations.django import sagaz_webhook_status_view, sagaz_webhook_view

        factory = RequestFactory()
        request = factory.post(
            "/",
            data=json.dumps({"order_id": "o-2"}),
            content_type="application/json",
            HTTP_X_CORRELATION_ID="d-9",
        )
        response = sagaz_webhook_view(request, "slow_orders")
        assert response.status_code == 202

        def status() -> dict:
            got = sagaz_webhook_status_view(factory.get("/"), "slow_orders", "d-9")
            return json.loads(got.content)

        body = _poll(status)

        assert body["status"] == "completed"
        assert seen["correlation_id"] == "d-9"


class TestCorrelationPropagation:
    async def test_steps_see_the_webhook_correlation_id(self, storage):
        before = SagaContextManager.get("correlation_id")
        await ws.webhook_accepted("trace-1", "slow_orders")
        await ws.process_webhook("trace-1", "slow_orders", {"order_id": "o-3"})
        for _ in range(100):
            if "correlation_id" in seen:
                break
            await asyncio.sleep(0.05)

        assert seen["correlation_id"] == "trace-1"
        assert SagaContextManager.get("correlation_id") == before


class TestLoopThread:
    def test_run_sync_runs_on_one_long_lived_loop(self):
        async def current_loop():
            return asyncio.get_running_loop()

        first = _webhook_loop.run_sync(current_loop())
        second = _webhook_loop.run_sync(current_loop())

        assert first is second
        assert first.is_running()

    def test_run_sync_propagates_errors(self):
        async def boom():
            msg = "nope"
            raise ValueError(msg)

        with pytest.raises(ValueError, match="nope"):
            _webhook_loop.run_sync(boom())

    def test_run_sync_from_the_loop_thread_is_refused(self):
        async def nested():
            coro = asyncio.sleep(0)
            try:
                _webhook_loop.run_sync(coro)
            finally:
                coro.close()

        with pytest.raises(RuntimeError, match="loop thread"):
            _webhook_loop.run_sync(nested())

    def test_shutdown_waits_for_running_work_then_restarts_lazily(self):
        done = []

        async def work():
            await asyncio.sleep(0.1)
            done.append(True)

        _webhook_loop.submit(work())
        _webhook_loop.shutdown(timeout=5)

        assert done == [True]

        async def current_loop():
            return asyncio.get_running_loop()

        assert _webhook_loop.run_sync(current_loop()).is_running()

    def test_shutdown_cancels_work_past_the_grace_period(self):
        async def forever():
            await asyncio.sleep(3600)

        future = _webhook_loop.submit(forever())
        _webhook_loop.shutdown(timeout=0.1)

        assert future.cancelled()
