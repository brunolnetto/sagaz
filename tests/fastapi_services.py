"""Run the FastAPI services of a documentation example as uvicorn processes.

The choreography examples of the docs are several FastAPI apps, one per service, that
share a Redis stream (``docker compose up`` runs them for a reader). The tests start the
same apps as subprocesses on free ports, each with its own saga log in a folder, and drive
them over HTTP. A restart is a stop (SIGTERM: uvicorn shuts the app down, its lifespan
stops the engine) and a start on the same database.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx

from sagaz.choreography import Event
from sagaz.choreography.buses._redis_fields import event_to_fields, fields_to_event

if TYPE_CHECKING:
    import redis

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs/library/examples/code"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Services:
    """The services of the example in *folder*, each run by uvicorn, on *redis_url*.

    Each service's saga log is ``sqlite://<data>/<service>.db``; *env* adds variables
    to every service (and the client). ``url(name)`` is where a service listens.
    """

    def __init__(
        self, folder: Path, names: list[str], redis_url: str, data: Path, env: dict[str, str]
    ) -> None:
        self.folder = folder
        self.data = data
        self.stream = f"docs-{folder.name}-{uuid4().hex[:8]}"
        self.redis_url = redis_url
        # This checkout's sagaz, whatever the interpreter has installed.
        path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
        self.env = {**os.environ, "PYTHONPATH": path, "REDIS_URL": redis_url, **env}
        self.env["STREAM"] = self.stream
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"  # nothing written next to the docs
        self.ports = {name: free_port() for name in names}
        self.processes: dict[str, subprocess.Popen[bytes]] = {}

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.ports[name]}"

    def client_env(self) -> dict[str, str]:
        """The client's environment: ``<NAME>_URL`` for each service."""
        urls = {f"{name.upper()}_URL": self.url(name) for name in self.ports}
        return {**self.env, **urls}

    def start(self, *names: str) -> None:
        for name in names or tuple(self.ports):
            log = (self.data / f"{name}.log").open("ab")
            env = {**self.env, "SAGA_LOG_URL": f"sqlite://{self.data / name}.db"}
            command = [sys.executable, "-m", "uvicorn", f"{name}:app", "--app-dir"]
            command += [str(self.folder), "--port", str(self.ports[name])]
            command += ["--host", "127.0.0.1", "--log-level", "warning"]
            self.processes[name] = subprocess.Popen(  # noqa: S603 - this interpreter
                command, cwd=self.data, env=env, stdout=log, stderr=subprocess.STDOUT
            )
            log.close()
        for name in names or tuple(self.ports):
            self._wait_ready(name)

    def _wait_ready(self, name: str) -> None:
        """Until the app answers: uvicorn serves once the lifespan (the engine) started."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.processes[name].poll() is not None:
                break
            with contextlib.suppress(httpx.HTTPError):
                httpx.get(f"{self.url(name)}/openapi.json", timeout=1).raise_for_status()
                return
            time.sleep(0.1)
        msg = f"{name} did not start:\n{self.output(name)}"
        raise RuntimeError(msg)

    def stop(self, *names: str) -> None:
        for name in names or tuple(self.processes):
            process = self.processes.pop(name, None)
            if process is None:
                continue
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def restart(self, *names: str) -> None:
        self.stop(*names)
        self.start(*names)

    def output(self, name: str) -> str:
        path = self.data / f"{name}.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def run_client(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        """Run the example's ``client.py``, as a reader does, against these services."""
        return subprocess.run(  # noqa: S603 - a file of this repository, this interpreter
            [sys.executable, str(self.folder / "client.py"), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self.client_env(),
            check=False,
        )

    def _redis(self) -> redis.Redis:
        import redis

        return redis.Redis.from_url(self.redis_url)

    def events(self) -> list[Event]:
        """Every event on the example's stream, in the order the bus received them."""
        with self._redis() as client:
            return [fields_to_event(fields) for _, fields in client.xrange(self.stream)]

    def kinds(self) -> list[str]:
        return [event.event_type for event in self.events()]

    def publish(self, event: Event) -> None:
        """Put *event* on the stream, as a service's bus does."""
        with self._redis() as client:
            client.xadd(self.stream, event_to_fields(event))  # type: ignore[arg-type]

    def drained(self, timeout: float = 20) -> None:
        """Until every service read and handled each event on the stream so far."""
        deadline = time.monotonic() + timeout
        with self._redis() as client:
            while time.monotonic() < deadline:
                last = client.xrevrange(self.stream, count=1)
                groups = client.xinfo_groups(self.stream)
                if (
                    last
                    and len(groups) == len(self.ports)
                    and all(
                        group["last-delivered-id"] == last[0][0] and group["pending"] == 0
                        for group in groups
                    )
                ):
                    return
                time.sleep(0.05)
        msg = f"the services did not handle every event of {self.stream}"
        raise TimeoutError(msg)

    def drop_stream(self) -> None:
        with self._redis() as client:
            client.delete(self.stream)


@contextlib.contextmanager
def running(
    example: str,
    names: list[str],
    redis_url: str,
    data: Path,
    env: dict[str, str] | None = None,
) -> Iterator[Services]:
    """Start the services *names* of ``docs/library/examples/code/<example>``; stop them."""
    services = Services(EXAMPLES / example, names, redis_url, data, env or {})
    try:
        services.start()
        yield services
    finally:
        services.stop()
        services.drop_stream()
