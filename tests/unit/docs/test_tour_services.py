"""The choreography tour's steps run as services, and print what their pages show (#630).

Each step of the tour's choreography pages is a folder under ``docs/library/tour/code/``:
one FastAPI app per service, a ``docker-compose.yaml`` that runs them for readers, and a
``client.py`` that drives them over HTTP, next to ``client.out``, what it prints. The
integration tests start the same apps with uvicorn against the test Redis (see
``tests/fastapi_services.py``); the others check that each folder, its compose file and its pages
agree. To record an output again, run the step with Docker and save what the client prints::

    docker compose run --rm client > client.out
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

from tests.fastapi_services import Services

ROOT = Path(__file__).resolve().parents[3]
TOUR = ROOT / "docs/library/tour/code"
#: The modules of a step that are not services.
NOT_SERVICES = {"checkout", "client"}
#: Per step, its services, and a line each one prints while the client runs.
STEPS: dict[str, dict[str, str | None]] = {
    "choreography": {
        "orders": "orders: order o-1 is on its way",
        "inventory": "inventory: reserving book",
        "shipping": "shipping: sending book",
    },
    "choreography_compensation": {
        "orders": None,
        "inventory": "inventory: releasing book",
        "payments": "payments: declining 500",
        "tracker": None,
    },
    "choreography_pivot": {
        "orders": None,
        "inventory": "inventory: stock reserved",
        "payments": "payments: card charged",
        "shipping": "shipping: no carrier",
        "tracker": None,
    },
}
INCLUDE = re.compile(r'--8<-- "([\w./-]+)"')


def test_every_step_folder_is_tested():
    folders = {path.parent.name for path in TOUR.glob("*/docker-compose.yaml")}
    assert folders == set(STEPS)


@pytest.mark.parametrize("step", sorted(STEPS))
def test_the_compose_file_runs_every_service_of_the_step(step: str):
    folder = TOUR / step
    modules = {path.stem for path in folder.glob("*.py")} - NOT_SERVICES
    assert modules == set(STEPS[step])
    compose = yaml.safe_load((folder / "docker-compose.yaml").read_text(encoding="utf-8"))
    assert set(compose["services"]) == {"redis", "client", *modules}
    for name in modules:
        assert compose["services"][name]["command"][1] == f"{name}:app"
    assert set(compose["services"]["client"]["depends_on"]) == modules


@pytest.mark.parametrize("step", sorted(STEPS))
def test_every_file_of_the_step_is_shown_on_a_page(step: str):
    pages = (ROOT / "docs/library/tour").glob("*.md")
    shown = {name for page in pages for name in INCLUDE.findall(page.read_text(encoding="utf-8"))}
    folder = TOUR / step
    for file in [*folder.glob("*.py"), folder / "client.out"]:
        assert file.relative_to(ROOT).as_posix() in shown, f"{file.name} of {step} is on no page"


@pytest.fixture
def bus_url(redis_url: str) -> str:
    """The test Redis, with the database index of ``SAGAZ_TEST_REDIS_URL`` if set."""
    return os.environ.get("SAGAZ_TEST_REDIS_URL") or redis_url


@pytest.mark.integration
@pytest.mark.parametrize("step", sorted(STEPS))
def test_the_step_prints_what_its_page_shows(step: str, bus_url: str, tmp_path: Path):
    folder = TOUR / step
    with Services(folder, list(STEPS[step]), bus_url, tmp_path) as running:
        env = {"ORDERS_URL": running.url("orders")}
        if "tracker" in STEPS[step]:
            env["TRACKER_URL"] = running.url("tracker")
        client = running.client(env)
        assert client.returncode == 0, client.stderr
        assert client.stderr == "", "a client prints nothing but its output"
        assert client.stdout == (folder / "client.out").read_text(encoding="utf-8")
        for name, line in STEPS[step].items():
            if line is not None:
                assert line in running.output(name), running.output(name)
