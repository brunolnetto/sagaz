"""Run a documentation example's FastAPI services as uvicorn processes (#630).

A choreography example is a folder with one module per service (each exposes ``app``),
a ``docker-compose.yaml`` for readers and a ``client.py`` that drives the services over
HTTP. The tests start the same apps with uvicorn, against the Redis of the test run:
every service in its own process, with its own working directory (where its SQLite
saga log goes) and the bus on a stream of its own, deleted afterwards.

    with Services(folder, ["orders", "tracker"], redis_url, tmp_path) as running:
        client = running.client({"ORDERS_URL": running.url("orders")})
        assert client.stdout == (folder / "client.out").read_text()
        assert "orders: ..." in running.output("orders")
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import TracebackType
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[3]
#: Seconds a service may take to listen, and the client to finish.
STARTUP = 60.0
CLIENT = 120.0


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Services:
    """The services of *folder*, started on enter and stopped on exit."""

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

    def output(self, name: str) -> str:
        """What service *name* printed so far (stdout and stderr)."""
        return (self.workdir / name / "output.txt").read_text(encoding="utf-8")

    def __enter__(self) -> Services:
        try:
            for name in self.names:
                self._start(name)
            for name in self.names:
                self._wait(name)
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._stop()

    def client(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """Run the folder's ``client.py`` with *env* (the services' URLs)."""
        return subprocess.run(  # noqa: S603 - a file of this repository, run by this interpreter
            [sys.executable, str(self.folder / "client.py")],
            capture_output=True,
            text=True,
            timeout=CLIENT,
            cwd=self.workdir,
            env=self.env(env),
            check=False,
        )

    def _start(self, name: str) -> None:
        home = self.workdir / name
        home.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, "-m", "uvicorn", f"{name}:app", "--app-dir", str(self.folder)]
        command += ["--host", "127.0.0.1", "--port", str(self._ports[name])]
        command += ["--log-level", "warning"]
        with (home / "output.txt").open("wb") as output:
            self._processes[name] = subprocess.Popen(  # noqa: S603 - this interpreter
                command, cwd=home, env=self.env(), stdout=output, stderr=subprocess.STDOUT
            )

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

    def _stop(self) -> None:
        for process in self._processes.values():
            process.terminate()
        for process in self._processes.values():
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self._drop_stream()

    def _drop_stream(self) -> None:
        import redis

        client = redis.Redis.from_url(self.redis_url)
        try:
            keys = list(client.scan_iter(match=f"{self.stream}*"))
            if keys:
                client.delete(*keys)
        finally:
            client.close()
