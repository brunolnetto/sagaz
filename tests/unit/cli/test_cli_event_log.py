"""``sagaz event-log`` against a SQLite saga log (#57)."""

from __future__ import annotations

import asyncio
import json

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli
from sagaz.core.exceptions import SagaFailedError
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit.core.test_event_sourcing import make_saga


@pytest.fixture
def store_url(tmp_path):
    path = tmp_path / "log.db"

    async def record() -> None:
        async with SQLiteSagaLogStore(str(path)) as store:
            await make_saga(store).run({"order_id": "o-1"}, saga_id="ok", tenant="acme")
            with pytest.raises(SagaFailedError):
                await make_saga(store, fail_charge=True).run({"order_id": "o-2"}, saga_id="bad")

    asyncio.run(record())
    return f"sqlite://{path}"


def invoke(*args):
    return CliRunner().invoke(cli, ["event-log", *args])


def test_timeline(store_url):
    result = invoke("bad", "--saga-log-url", store_url)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "Saga bad (order, tenant default): rolled_back"
    assert "StepFailed" in lines[3]
    assert "charge  ValueError: card declined" in lines[3]
    assert lines[4].split()[3:5] == ["CompensationStarted", "charge"]
    assert lines[6].endswith("ms")


def test_tenant_and_json(store_url):
    assert invoke("ok", "--saga-log-url", store_url).exit_code == 1  # other tenant
    result = invoke("ok", "--saga-log-url", store_url, "--tenant", "acme", "--json")
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    sequences = [e["sequence"] for e in document["events"]]  # the shell's journal rows between
    assert len(sequences) == 4
    assert sequences == sorted(set(sequences))
    assert document["state"]["status"] == "completed"


def test_unknown_saga(store_url):
    result = invoke("missing", "--saga-log-url", store_url)
    assert result.exit_code == 1
    assert "No events for saga 'missing'" in result.output


def test_the_log_url_from_env(store_url, monkeypatch):
    monkeypatch.setenv("SAGAZ_SAGA_LOG_URL", store_url)
    assert invoke("bad").exit_code == 0
