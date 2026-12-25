"""The choreography template's services, run as the containers run them (uvicorn).

Starts the four FastAPI apps of ``sagaz/deployment/resources/local/choreography/services/``
as uvicorn subprocesses on the Redis Streams bus, each participant and the initiator on a
SQLite saga log of its own, then runs the ``choreography_redis`` demonstration's checks
against them over HTTP: one order completes, one is declined and compensated. The
``deployment-templates`` workflow runs the same apps in Docker, on each template's bus.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
pytest.importorskip("redis")

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "sagaz" / "deployment" / "resources" / "local" / "choreography" / "services"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _healthy(url: str, process: subprocess.Popen[bytes], log: Path, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(f"{url} exited with {process.returncode}:\n{log.read_text()}")
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=2):
                return
        except OSError:
            time.sleep(0.3)
    pytest.fail(f"{url} did not answer /health in {timeout:.0f}s")


@pytest.fixture
def services(tmp_path, redis_url) -> Iterator[dict[str, str]]:
    """The four services, each on a port of its own; their base URLs by name."""
    bus_url = os.environ.get("SAGAZ_TEST_REDIS_URL") or redis_url
    common = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
        "BUS": "redis",
        "REDIS_URL": bus_url,
        "STREAM": f"sagaz.orders.{uuid4().hex[:8]}",
    }
    urls: dict[str, str] = {}
    running: list[subprocess.Popen[bytes]] = []
    try:
        for name in ("tracker", "inventory", "payments", "orders"):
            env = {**common, "SAGA_LOG_URL": f"sqlite://{tmp_path / name}.db"}
            if name == "tracker":
                env.pop("SAGA_LOG_URL")
            port = _free_port()
            command = [sys.executable, "-m", "uvicorn", f"{name}:app", "--port", str(port)]
            log = tmp_path / f"{name}.log"
            with log.open("wb") as output:
                process = subprocess.Popen(
                    command, cwd=SERVICES, env=env, stdout=output, stderr=subprocess.STDOUT
                )
            running.append(process)
            urls[name] = f"http://127.0.0.1:{port}"
            _healthy(urls[name], process, log)
        yield urls
    finally:
        for process in running:
            process.terminate()
        for process in running:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


async def test_one_order_completes_and_one_is_compensated(services, capsys):
    from sagaz.demonstrations.topologies.choreography_redis.main import check_orders

    await check_orders(services["orders"], [services["tracker"]])
    out = capsys.readouterr().out
    assert "ok: o-1 is completed" in out
    assert "ok: inventory compensated o-2" in out
