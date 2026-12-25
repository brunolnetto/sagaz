"""``sagaz saga list --status``: the sagas that wait for a person (#674).

The same scenarios run against a memory and a SQLite saga log (``tests/integration/test_saga_list_postgresql.py`` runs them on PostgreSQL).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from click.testing import CliRunner

import sagaz.core.storage.saga_log as saga_log_module
from sagaz.cli.app import cli
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.types import SagaStatus
from tests.unit.cli._stopped_sagas import record


@pytest.fixture(scope="module")
def log_url(tmp_path_factory) -> str:
    """A SQLite saga log holding ``RUNS``, recorded once."""
    log_path = tmp_path_factory.mktemp("stopped") / "log.db"

    async def recorded() -> None:
        log = SQLiteSagaLogStore(str(log_path))
        try:
            await record(log=log)
        finally:
            await log.close()

    asyncio.run(recorded())
    return f"sqlite://{log_path}"


@pytest.fixture(params=["memory", "sqlite"])
def source(request, log_url, monkeypatch) -> list[str]:
    """The options that point ``saga list`` at a saga log holding ``RUNS``."""
    if request.param == "memory":
        memory = InMemorySagaLogStore()
        asyncio.run(record(log=memory))
        monkeypatch.setattr(saga_log_module, "create_saga_log_store", lambda url: memory)
        return ["--saga-log-url", "memory://"]
    return ["--saga-log-url", log_url]


def saga_list(source: list[str], *args: str) -> Any:
    result = CliRunner().invoke(cli, ["saga", "list", *source, *args])
    assert result.exit_code == 0, result.output
    return result.output


def listed(source: list[str], *args: str) -> list[dict[str, Any]]:
    return json.loads(saga_list(source, *args, "--json"))


class TestWaitingSagas:
    def test_partially_committed_with_the_failed_step(self, source):
        rows = listed(source, "--status", "partially_committed")
        assert sorted(row["saga_id"] for row in rows) == ["p-1", "p-2"]
        for row in rows:
            assert row["saga_name"] == "order"
            assert row["tenant_id"] == "default"
            assert row["status"] == "partially_committed"
            assert row["failed_step"] == "ship"
            assert "no truck" in row["error"]
            assert row["stopped_at"]

    def test_forward_recovery(self, source):
        (row,) = listed(source, "--status", "forward_recovery")
        assert (row["saga_id"], row["failed_step"]) == ("f-1", "ship")

    def test_the_table(self, source):
        output = saga_list(source, "--status", "forward_recovery")
        header, line = output.splitlines()
        assert header.split() == ["SAGA", "ID", "NAME", "TENANT", "STATUS", "FAILED", "STEP"] + [
            "UNDOABLE",
            "STOPPED",
            "AT",
        ]
        assert line.split()[:5] == ["f-1", "order", "default", "forward_recovery", "ship"]

    def test_json_fields(self, source):
        (row,) = listed(source, "--status", "forward_recovery")
        assert set(row) == {
            "saga_id",
            "saga_name",
            "tenant_id",
            "status",
            "failed_step",
            "error",
            "undoable",
            "stopped_at",
        }


class TestTenants:
    def test_a_tenant_sees_only_its_own(self, source):
        rows = listed(source, "--status", "partially_committed", "--tenant", "acme")
        assert [(row["saga_id"], row["tenant_id"]) for row in rows] == [("p-acme", "acme")]

    def test_an_unknown_tenant_sees_nothing(self, source):
        assert listed(source, "--status", "forward_recovery", "--tenant", "globex") == []

    def test_every_tenant_on_request(self, source):
        rows = listed(source, "--status", "forward_recovery", "--all-tenants")
        assert sorted((row["saga_id"], row["tenant_id"]) for row in rows) == [
            ("f-1", "default"),
            ("f-acme", "acme"),
        ]

    def test_not_both(self, source):
        result = CliRunner().invoke(
            cli, ["saga", "list", *source, "--status", "failed", "--all-tenants", "--tenant", "a"]
        )
        assert result.exit_code == 2
        assert "not both" in result.output

    def test_an_invalid_tenant_is_refused(self, source):
        result = CliRunner().invoke(
            cli, ["saga", "list", *source, "--status", "failed", "--tenant", "*"]
        )
        assert result.exit_code == 1
        assert "Invalid tenant id" in result.output


class TestPages:
    def test_limit_and_offset(self, source):
        first = listed(source, "--status", "partially_committed", "--limit", "1")
        second = listed(source, "--status", "partially_committed", "--limit", "1", "--offset", "1")
        assert len(first) == len(second) == 1
        assert {first[0]["saga_id"], second[0]["saga_id"]} == {"p-1", "p-2"}
        assert listed(source, "--status", "partially_committed", "--offset", "2") == []

    def test_a_full_page_says_more_may_follow(self, source):
        output = saga_list(source, "--status", "partially_committed", "--limit", "1")
        assert output.splitlines()[-1] == "More may follow: --offset 1"


class TestEmpty:
    def test_nothing_found(self, source):
        assert saga_list(source, "--status", "compensating") == "Nothing found.\n"
        assert listed(source, "--status", "compensating") == []

    def test_nothing_after_the_offset(self, source):
        output = saga_list(source, "--status", "forward_recovery", "--offset", "5")
        assert output == "Nothing after the first 5.\n"


def test_a_source_is_required():
    result = CliRunner(env={"SAGAZ_STORAGE_URL": None, "SAGAZ_SAGA_LOG_URL": None}).invoke(
        cli, ["saga", "list", "--status", "failed"]
    )
    assert result.exit_code == 2
    assert "--saga-log-url" in result.output
