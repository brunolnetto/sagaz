"""The choreography examples that run as services print what their pages show.

``docs/library/examples/code/<example>/`` holds one FastAPI app per service, the
``docker-compose.yaml`` a reader runs them with, and ``client.py``, which drives the
scenario over HTTP. Its output is recorded next to it (``<command>.out``) and included in
the page. These tests start the same apps as uvicorn processes on the test Redis and
compare what the client prints with the recorded output; to record it again, run the
services (``docker compose up -d --wait``) and ``python client.py [command] > <file>``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.fastapi_services import EXAMPLES, ROOT, Services

SERVICES = {
    "order_fulfilment": ["orders", "inventory", "payments", "shipping", "tracker"],
    "approval": ["orders", "approvals", "shipping", "tracker"],
}
PAGES = {
    "order_fulfilment": ROOT / "docs/library/examples/order-fulfilment.md",
    "approval": ROOT / "docs/library/waiting-for-a-person.md",
}
INCLUDE = re.compile(r'--8<-- "([\w./-]+)"')


def prints_what_the_page_shows(services: Services, command: str, recorded: str) -> None:
    run = services.client(None, *([command] if command else []))
    assert run.returncode == 0, run.stderr
    assert run.stderr == "", "the client prints nothing but its output"
    assert run.stdout == (services.folder / recorded).read_text(encoding="utf-8")


@pytest.mark.integration
def test_order_fulfilment_prints_what_its_page_shows(example_redis_url, tmp_path):
    names = SERVICES["order_fulfilment"]
    folder = EXAMPLES / "order_fulfilment"
    with Services(folder, names, example_redis_url, tmp_path) as services:
        prints_what_the_page_shows(services, "", "client.out")


@pytest.mark.integration
def test_approval_prints_what_its_page_shows(example_redis_url, tmp_path):
    folder = EXAMPLES / "approval"
    with Services(folder, SERVICES["approval"], example_redis_url, tmp_path) as services:
        prints_what_the_page_shows(services, "submit", "submit.out")
        services.restart("orders", "approvals", "shipping")  # the waits outlive them
        prints_what_the_page_shows(services, "answer", "answer.out")


@pytest.mark.parametrize("example", sorted(SERVICES))
def test_the_compose_file_runs_every_service_on_a_log_of_its_own(example):
    folder = EXAMPLES / example
    compose = yaml.safe_load((folder / "docker-compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    modules = sorted(p.stem for p in folder.glob("*.py") if p.stem not in ("protocol", "client"))
    assert modules == sorted(SERVICES[example])
    logs = []
    for name in modules:
        assert services[name]["command"][:2] == ["uvicorn", f"{name}:app"]
        if name != "tracker":  # the tracker keeps the statuses in memory
            logs.append(services[name]["environment"]["SAGA_LOG_URL"])
    assert len(set(logs)) == len(logs), "each service has its own saga log"
    assert services["client"]["entrypoint"] == ["python", "client.py"]


@pytest.mark.parametrize("example", sorted(SERVICES))
def test_the_page_shows_every_file_of_the_example(example):
    shown = set(INCLUDE.findall(PAGES[example].read_text(encoding="utf-8")))
    folder = EXAMPLES / example
    files = [*folder.glob("*.py"), *folder.glob("*.out"), folder / "docker-compose.yaml"]
    for file in files:
        assert file.relative_to(ROOT).as_posix() in shown, f"{file.name} is not on the page"
