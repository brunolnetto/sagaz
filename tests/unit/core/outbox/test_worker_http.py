"""The worker's HTTP endpoints: /metrics, /health/live, /health/ready (#943)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from sagaz.core.outbox import InMemoryBroker, InMemoryOutboxStorage, OutboxWorker
from sagaz.core.outbox._worker_http import start_worker_http


async def _get(port: int, path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: x\r\nAccept: */*\r\n\r\n".encode())
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    headers = dict(line.split(": ", 1) for line in lines[1:])
    return status, headers, body


@pytest.fixture
async def worker() -> OutboxWorker:
    broker = InMemoryBroker()
    return OutboxWorker(InMemoryOutboxStorage(), broker)


@pytest.fixture
async def port(worker: OutboxWorker):  # type: ignore[no-untyped-def]
    server = await start_worker_http(worker, port=0, host="127.0.0.1")
    yield server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()


async def test_liveness_answers_while_the_event_loop_runs(port: int) -> None:
    status, _, body = await _get(port, "/health/live")
    assert status == 200
    assert body == b"ok\n"


async def test_not_ready_before_the_worker_runs(port: int) -> None:
    status, _, _ = await _get(port, "/health/ready")
    assert status == 503


async def test_ready_while_running_with_a_connected_broker(worker: OutboxWorker, port: int) -> None:
    await worker.broker.connect()
    worker._running = True
    status, _, body = await _get(port, "/health/ready")
    assert (status, body) == (200, b"ready\n")


async def test_not_ready_when_the_broker_is_disconnected(worker: OutboxWorker, port: int) -> None:
    worker._running = True
    status, _, body = await _get(port, "/health/ready")
    assert status == 503
    assert b"broker" in body


async def test_metrics_serves_the_prometheus_registry(port: int) -> None:
    pytest.importorskip("prometheus_client")
    status, headers, body = await _get(port, "/metrics")
    assert status == 200
    assert headers["Content-Type"].startswith("text/plain")
    assert b"sagaz_outbox_published_events_total" in body
    assert int(headers["Content-Length"]) == len(body)


async def test_head_returns_no_body(port: int) -> None:
    status, headers, body = await _get(port, "/health/live", method="HEAD")
    assert status == 200
    assert body == b""
    assert headers["Content-Length"] == "3"


async def test_unknown_path_and_method(port: int) -> None:
    assert (await _get(port, "/nope"))[0] == 404
    assert (await _get(port, "/metrics", method="POST"))[0] == 405


async def test_a_query_string_is_ignored(port: int) -> None:
    assert (await _get(port, "/health/live?x=1"))[0] == 200


async def test_a_garbled_request_is_refused(port: int) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"garbage\r\n\r\n")
    await writer.drain()
    raw = await reader.read()
    writer.close()
    assert raw.startswith(b"HTTP/1.1 400")


async def test_metrics_without_prometheus_client(
    port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sagaz.core.outbox._worker_http as http

    monkeypatch.setattr(http, "_exposition", lambda: None)
    status, _, body = await _get(port, "/metrics")
    assert status == 503
    assert b"prometheus-client" in body


# --- python -m sagaz.core.outbox.worker serves them on METRICS_PORT -----------------


def _stub_process(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], MagicMock]:
    """Stub the worker's storage, broker and loop; the ports served, and the server."""
    import sagaz.core.outbox.worker as worker_module

    served: list[int] = []
    server = MagicMock()

    async def fake_start(worker: object, port: int) -> MagicMock:
        served.append(port)
        return server

    worker = AsyncMock()
    worker.worker_id = "w"
    monkeypatch.setattr(worker_module, "get_storage", AsyncMock)
    monkeypatch.setattr(worker_module, "get_broker", AsyncMock)
    monkeypatch.setattr(worker_module, "get_cdc_source", lambda: None)
    monkeypatch.setattr(worker_module, "OutboxWorker", lambda **_: worker)
    monkeypatch.setattr(worker_module, "start_worker_http", fake_start)
    monkeypatch.setattr(worker_module, "configure_worker_logging", lambda _settings: None)
    return served, server


@pytest.mark.parametrize(("value", "expected"), [("9123", [9123]), (None, [8000]), ("0", [])])
async def test_main_serves_on_metrics_port(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: list[int]
) -> None:
    import sagaz.core.outbox.worker as worker_module

    monkeypatch.delenv("SAGAZ_METRICS_PORT", raising=False)
    if value is None:
        monkeypatch.delenv("METRICS_PORT", raising=False)
    else:
        monkeypatch.setenv("METRICS_PORT", value)
    served, server = _stub_process(monkeypatch)
    await worker_module.main()
    assert served == expected
    assert server.close.call_count == len(expected)  # closed on the way out
