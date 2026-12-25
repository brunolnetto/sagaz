"""Run the FastAPI services of a documentation example as uvicorn processes.

The choreography examples of the docs are several FastAPI apps, one per service, that
share a Redis stream (``docker compose up`` runs them for a reader). The tests start the
same apps as subprocesses on free ports, each with its own saga log in a folder, and drive
them over HTTP. A restart is a stop (SIGTERM: uvicorn shuts the app down, its lifespan
stops the engine) and a start on the same database.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx

from sagaz.choreography import Event
from sagaz.choreography.buses._redis_fields import event_to_fields, fields_to_event

if TYPE_CHECKING:
    import redis

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs/library/examples/code"


#: Seconds a service may take to listen, and the client to finish.
STARTUP = 60.0
CLIENT = 120.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Services:
    """The services *names* of *folder*, started on enter and stopped on exit.

    The interface follows ``tests/unit/docs/_services.py`` of the tour (#1089), so that
    the two can become one. Each service runs in its own working directory,
    ``<workdir>/<name>``, where its SQLite saga log (and any file of its own) goes.
    """

    def __init__(self, folder: Path, names: list[str], redis_url: str, workdir: Path) -> None:
        self.folder, self.names, self.workdir = folder, names, workdir
        self.redis_url = redis_url
        self.stream = f"sagaz.test.{uuid4().hex}"
        self._ports = {name: free_port() for name in names}
        self._processes: dict[str, subprocess.Popen[bytes]] = {}

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        # The sagaz of this checkout, whatever the working directory.
        path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
        base = {
            "REDIS_URL": self.redis_url,
            "STREAM": self.stream,
            "PYTHONPATH": path,
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",  # nothing written next to the docs
        }
        return {**os.environ, **base, **(extra or {})}

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self._ports[name]}"

    def home(self, name: str) -> Path:
        """The working directory of service *name*."""
        return self.workdir / name

    def output(self, name: str) -> str:
        """What service *name* printed so far (stdout and stderr)."""
        path = self.home(name) / "output.txt"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def __enter__(self) -> Services:
        try:
            self.start()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.stop()
        self._drop_stream()

    def client(
        self, env: dict[str, str] | None = None, *args: str
    ) -> subprocess.CompletedProcess[str]:
        """Run the folder's ``client.py`` with *args*, as a reader does. Without *env*, it
        gets ``<NAME>_URL`` for each service."""
        urls = {f"{name.upper()}_URL": self.url(name) for name in self.names}
        return subprocess.run(  # noqa: S603 - a file of this repository, this interpreter
            [sys.executable, str(self.folder / "client.py"), *args],
            capture_output=True,
            text=True,
            timeout=CLIENT,
            cwd=self.workdir,
            env=self.env(urls if env is None else env),
            check=False,
        )

    def start(self, *names: str) -> None:
        """Start *names* (default: all) and wait until each listens."""
        for name in names or self.names:
            home = self.home(name)
            home.mkdir(parents=True, exist_ok=True)
            command = [sys.executable, "-m", "uvicorn", f"{name}:app", "--app-dir"]
            command += [str(self.folder), "--host", "127.0.0.1"]
            command += ["--port", str(self._ports[name]), "--log-level", "warning"]
            with (home / "output.txt").open("ab") as output:
                self._processes[name] = subprocess.Popen(  # noqa: S603 - this interpreter
                    command, cwd=home, env=self.env(), stdout=output, stderr=subprocess.STDOUT
                )
        for name in names or self.names:
            self._wait(name)

    def _wait(self, name: str) -> None:
        """Until *name* answers HTTP: its lifespan has started the engine (or tracker)."""
        deadline = time.monotonic() + STARTUP
        while time.monotonic() < deadline:
            if self._processes[name].poll() is not None:
                msg = f"{name} exited:\n{self.output(name)}"
                raise RuntimeError(msg)
            try:
                httpx.get(f"{self.url(name)}/openapi.json", timeout=1.0)
            except httpx.TransportError:
                time.sleep(0.1)
            else:
                return
        msg = f"{name} did not listen within {STARTUP}s:\n{self.output(name)}"
        raise TimeoutError(msg)

    def stop(self, *names: str) -> None:
        """Stop *names* (default: all): SIGTERM, so the lifespan stops the engine."""
        stopping = [self._processes.pop(n) for n in names or self.names if n in self._processes]
        for process in stopping:
            process.terminate()
        for process in stopping:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def restart(self, *names: str) -> None:
        """Stop and start *names*, on the same databases and consumer groups."""
        self.stop(*names)
        self.start(*names)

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
                    and len(groups) == len(self.names)
                    and all(
                        group["last-delivered-id"] == last[0][0] and group["pending"] == 0
                        for group in groups
                    )
                ):
                    return
                time.sleep(0.05)
        msg = f"the services did not handle every event of {self.stream}"
        raise TimeoutError(msg)

    def _drop_stream(self) -> None:
        with self._redis() as client:
            keys = list(client.scan_iter(match=f"{self.stream}*"))
            if keys:
                client.delete(*keys)
