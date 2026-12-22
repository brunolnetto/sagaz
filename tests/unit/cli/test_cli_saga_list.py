"""``sagaz saga list --status``: the sagas that wait for a person (#674).

The same scenarios run against a memory and a SQLite saga storage and a unified saga
log (``tests/integration/test_saga_list_postgresql.py`` runs them on PostgreSQL).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from click.testing import CliRunner

import sagaz.core.storage as storage_module
from sagaz.cli.app import cli
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.types import SagaStatus
from tests.unit.cli._stopped_sagas import record


class _Manager:
    """A storage manager over one in-memory saga storage, shared by every command."""

    def __init__(self, saga: InMemorySagaStorage) -> None:
        self.saga = saga

    async def __aenter__(self) -> _Manager:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass


@pytest.fixture(scope="module")
def files(tmp_path_factory) -> dict[str, str]:
    """A SQLite saga storage and a SQLite saga log holding ``RUNS``, recorded once."""
    folder = tmp_path_factory.mktemp("stopped")
    sagas, log_path = folder / "sagas.db", folder / "log.db"

    async def recorded() -> None:
        async with SQLiteSagaStorage(str(sagas)) as storage:
            await record(storage=storage)
        log = SQLiteSagaLogStore(str(log_path))
        try:
            await record(log=log)
        finally:
            await log.close()

    asyncio.run(recorded())
    return {"sqlite": f"sqlite:///{sagas}", "unified": f"sqlite://{log_path}"}


@pytest.fixture(params=["memory", "sqlite", "unified"])
def source(request, files, monkeypatch) -> list[str]:
    """The options that point ``saga list`` at a store holding ``RUNS``."""
    if request.param == "memory":
        memory = InMemorySagaStorage()
        asyncio.run(record(storage=memory))
        monkeypatch.setattr(
            storage_module, "create_storage_manager", lambda url=None, **_: _Manager(memory)
        )
        return ["--storage-url", "memory://"]
    if request.param == "sqlite":
        return ["--storage-url", files["sqlite"]]
    return ["--saga-log-url", files["unified"]]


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
    assert "--storage-url" in result.output


async def test_tracker_records_and_reserved_records_are_not_sagas():
    """The tracker's ``choreography`` records share the storage; pages skip them."""
    from sagaz.cli._listing import list_sagas

    storage = InMemorySagaStorage()
    for index in range(150):  # more than one batch of the scan
        await storage.save_saga_state(
            f"c-{index}", "choreography", SagaStatus.PARTIALLY_COMMITTED, [], {}
        )
    await storage.save_saga_state(
        "__t", "__sagaz_tenants__", SagaStatus.PARTIALLY_COMMITTED, [], {}
    )
    await storage.save_saga_state("s-1", "order", SagaStatus.PARTIALLY_COMMITTED, [], {})
    rows = await list_sagas(storage, "partially_committed", limit=10, offset=0)
    assert [row["saga_id"] for row in rows] == ["s-1"]
    assert rows[0]["failed_step"] is None  # no step failed in this record


async def test_pages_span_batches():
    from sagaz.cli._listing import list_sagas

    storage = InMemorySagaStorage()
    for index in range(105):
        await storage.save_saga_state(f"s-{index}", "order", SagaStatus.FORWARD_RECOVERY, [], {})
    first = await list_sagas(storage, "forward_recovery", limit=100, offset=0)
    rest = await list_sagas(storage, "forward_recovery", limit=100, offset=100)
    assert len(first) == 100
    assert len(rest) == 5
    assert {row["saga_id"] for row in first + rest} == {f"s-{index}" for index in range(105)}
