"""The standalone worker's HTTP endpoints, on ``METRICS_PORT`` (#943).

* ``/metrics``: the Prometheus exposition of the global registry (503 without
  ``prometheus-client``);
* ``/health/live``: 200 while the worker's event loop answers;
* ``/health/ready``: 200 while the worker runs and its broker is connected, else 503
  with the reason.

The server runs on the worker's own event loop, so a loop that stops answering fails
the liveness probe. It speaks just enough HTTP/1.1 for probes and scrapes: ``GET`` and
``HEAD``, one request per connection.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Protocol

from sagaz.core.outbox._worker_logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable

_TEXT = "text/plain; charset=utf-8"
_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    503: "Service Unavailable",
}
_READ_TIMEOUT = 5.0
_MAX_HEADER_LINES = 100

Response = tuple[int, str, bytes]


class _Probed(Protocol):
    def readiness(self) -> str | None: ...


def _exposition() -> tuple[str, bytes] | None:
    """The registry's exposition and its content type, ``None`` without prometheus-client."""
    try:
        from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
    except ImportError:  # pragma: no cover - exercised by patching this function
        return None
    return CONTENT_TYPE_LATEST, generate_latest(REGISTRY)


def _metrics() -> Response:
    exposition = _exposition()
    if exposition is None:
        return 503, _TEXT, b"prometheus-client is not installed\n"
    content_type, body = exposition
    return 200, content_type, body


def _ready(worker: _Probed) -> Response:
    reason = worker.readiness()
    if reason is None:
        return 200, _TEXT, b"ready\n"
    return 503, _TEXT, f"not ready: {reason}\n".encode()


def route(method: str, target: str, worker: _Probed) -> Response:
    """The response to ``method target``."""
    if method not in ("GET", "HEAD"):
        return 405, _TEXT, b"method not allowed\n"
    routes: dict[str, Callable[[], Response]] = {
        "/metrics": _metrics,
        "/health/live": lambda: (200, _TEXT, b"ok\n"),
        "/health/ready": lambda: _ready(worker),
    }
    handler = routes.get(target.split("?", 1)[0])
    if handler is None:
        return 404, _TEXT, b"not found\n"
    return handler()


async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str] | None:
    """The method and target of the request; ``None`` if the request line is garbled."""
    request_line = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT)
    for _ in range(_MAX_HEADER_LINES):  # headers are not used
        if await asyncio.wait_for(reader.readline(), _READ_TIMEOUT) in (b"\r\n", b"\n", b""):
            break
    parts = request_line.decode("latin-1").split()
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        return None
    return parts[0], parts[1]


def _encode(status: int, content_type: str, body: bytes, *, head: bool) -> bytes:
    header = (
        f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    )
    return header.encode("latin-1") + (b"" if head else body)


async def _serve(
    worker: _Probed, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        request = await _read_request(reader)
        if request is None:
            writer.write(_encode(400, _TEXT, b"bad request\n", head=False))
        else:
            method, target = request
            status, content_type, body = route(method, target, worker)
            writer.write(_encode(status, content_type, body, head=method == "HEAD"))
        await writer.drain()
    except (TimeoutError, ConnectionError, UnicodeDecodeError):
        pass  # a client that hangs up or stalls gets nothing
    except Exception as e:  # never let a request take the worker down
        logger.warning(f"Worker HTTP request failed: {e}")
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def start_worker_http(
    worker: _Probed,
    port: int,
    host: str = "0.0.0.0",  # nosec B104 - a container's probes and scrapes come from outside
) -> asyncio.Server:
    """Serve the worker's endpoints on *host*:*port*; close the returned server to stop."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _serve(worker, reader, writer)

    server = await asyncio.start_server(serve, host, port)
    logger.info(f"Serving /metrics, /health/live and /health/ready on port {port}")
    return server
