"""The choreography templates run one FastAPI service per container, each on its own log.

``local/choreography/`` and its siblings run the apps of ``local/choreography/services/``
with uvicorn. Here, without Docker: each compose service runs an app that exists, each
participant and the initiator has a saga log of its own (a database the template
creates), and each app serves the routes the demonstrations and healthchecks call.
``tests/integration/test_choreography_template_services.py`` runs the apps.
"""

from __future__ import annotations

import importlib
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

LOCAL = Path(__file__).resolve().parents[3] / "sagaz" / "deployment" / "resources" / "local"
SERVICES = LOCAL / "choreography" / "services"
TEMPLATES = ["choreography", "choreography_kafka", "choreography_rabbitmq", "choreography_redpanda"]
APPS = {"orders", "inventory", "payments", "tracker"}


def _apps(template: str) -> dict[str, dict[str, Any]]:
    """The compose services of *template* that run one of the apps, by name."""
    compose = yaml.safe_load((LOCAL / template / "docker-compose.yaml").read_text())
    return {
        name: service
        for name, service in compose["services"].items()
        if service.get("command", [""])[0] == "uvicorn"
    }


@pytest.mark.parametrize("template", TEMPLATES)
def test_each_service_runs_an_app_of_the_services_folder(template):
    apps = _apps(template)
    modules = {service["command"][1].removesuffix(":app") for service in apps.values()}
    assert modules == APPS
    for module in modules:
        assert (SERVICES / f"{module}.py").exists()
    for service in apps.values():
        assert service["volumes"][0].endswith("services:/app:ro")
        assert "localhost:8000/health" in " ".join(service["healthcheck"]["test"])


@pytest.mark.parametrize("template", TEMPLATES)
def test_each_service_has_a_log_of_its_own(template):
    """The participants each have their own; the trackers share one of theirs."""
    apps = _apps(template)
    logs = {name: service["environment"]["SAGA_LOG_URL"] for name, service in apps.items()}
    services = {n: url for n, url in logs.items() if not n.startswith("tracker")}
    trackers = {url for n, url in logs.items() if n.startswith("tracker")}
    assert set(services) == {"orders", "inventory", "payments"}
    assert len(trackers) == 1  # Redpanda's two trackers record on one log
    every = [*services.values(), *trackers]
    assert len(set(every)) == len(every)
    names = {url.rsplit("/", 1)[1] for url in every}
    if template == "choreography":
        assert names == {"1", "2", "3", "4"}
        return
    created = set(re.findall(r"for database in ([\w ]+);", _databases())[0].split())
    assert names == created
    postgres = yaml.safe_load((LOCAL / template / "docker-compose.yaml").read_text())
    volumes = postgres["services"]["postgres"]["volumes"]
    assert "../choreography/databases.sh:/docker-entrypoint-initdb.d/databases.sh:ro" in volumes


def _databases() -> str:
    return (LOCAL / "choreography" / "databases.sh").read_text()


@pytest.fixture
def services(monkeypatch) -> Iterator[None]:
    """The services folder importable as the containers import it, then forgotten."""
    monkeypatch.delenv("SAGA_LOG_URL", raising=False)
    monkeypatch.setenv("BUS", "redis")
    monkeypatch.syspath_prepend(str(SERVICES))
    yield
    for name in [*APPS, "checkout"]:
        sys.modules.pop(name, None)


def _routes(module: str) -> set[tuple[str, str]]:
    app = importlib.import_module(module).app
    return {
        (method, route.path) for route in app.routes for method in getattr(route, "methods", ())
    }


@pytest.mark.usefixtures("services")
def test_each_app_serves_its_routes():
    for module in APPS:
        assert ("GET", "/health") in _routes(module)
    assert ("POST", "/orders") in _routes("orders")
    assert ("GET", "/transactions/{correlation_id}") in _routes("tracker")
