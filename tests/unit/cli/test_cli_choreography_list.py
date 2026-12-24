"""``sagaz choreography list --status``: transactions that wait for a person (#674).

A real choreography fails after its pivot (``tests/unit/test_choreography_pivot.py``) and
ends ``partially_committed``, recorded by a tracker in a SQLite saga storage or on a
SQLite unified saga log. Another tenant's transaction is written beside it.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from click.testing import CliRunner

from sagaz import RecoveryAction
from sagaz.choreography import ChoreographyTracker, TransactionStatus
from sagaz.cli.app import cli
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log import Coordination, LogWrite, Transaction
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus
from tests.unit._blueprint import ending
from tests.unit.test_choreography_pivot import COMPLETIONS, Run, Shop
from tests.unit.test_choreography_recovery_handlers import Run as StoppingRun
from tests.unit.test_choreography_recovery_handlers import Shop as StoppingShop


async def _in_storage(path: str) -> None:
    async with SQLiteSagaStorage(path) as storage:
        run = Run(Shop(fails="ship"))
        run.tracker = ChoreographyTracker(
            run.bus, choreography=ending(COMPLETIONS), storage=storage
        )
        assert await run.go() == "partially_committed"
        other = TransactionStatus(
            "t-acme",
            tenant_id="acme",
            status="partially_committed",
            failure={"participant": "billing", "failed_event_type": "x", "reason": "boom"},
        )
        with tenant_scope("acme"):  # as the tracker saves it in that tenant
            await storage.save_saga_state(
                "t-acme", "choreography", SagaStatus.PARTIALLY_COMMITTED, [], other.to_dict()
            )
        # An orchestrated saga in the same status is not a choreographed transaction.
        await storage.save_saga_state("s-1", "order", SagaStatus.PARTIALLY_COMMITTED, [], {})


async def _on_the_log(path: str) -> None:
    log = SQLiteSagaLogStore(path)
    try:
        assert await Run(Shop(fails="ship"), saga_log=log).go() == "partially_committed"
        other = Transaction(
            "t-acme",
            "orders",
            Coordination.CHOREOGRAPHED,
            status="partially_committed",
            tenant_id="acme",
        )
        with tenant_scope("acme"):
            await log.write(LogWrite(transaction=other))
        orchestrated = Transaction(
            "s-1", "order", Coordination.ORCHESTRATED, status="partially_committed"
        )
        await log.write(LogWrite(transaction=orchestrated))
    finally:
        await log.close()


def _stopping_shop() -> StoppingShop:
    return StoppingShop([RecoveryAction.MANUAL_INTERVENTION], failures=99)


async def _stopped_in_storage(path: str) -> None:
    async with SQLiteSagaStorage(path) as storage:
        run = StoppingRun(_stopping_shop())
        run.tracker = ChoreographyTracker(
            run.bus, choreography=ending(COMPLETIONS), storage=storage
        )
        assert await run.go() == "forward_recovery"


async def _stopped_on_the_log(path: str) -> None:
    log = SQLiteSagaLogStore(path)
    try:
        assert await StoppingRun(_stopping_shop(), saga_log=log).go() == "forward_recovery"
    finally:
        await log.close()


@pytest.fixture(scope="module")
def files(tmp_path_factory) -> dict[str, list[str]]:
    folder = tmp_path_factory.mktemp("choreography")
    sagas, log = folder / "sagas.db", folder / "log.db"
    asyncio.run(_in_storage(str(sagas)))
    asyncio.run(_on_the_log(str(log)))
    stopped = folder / "stopped.db", folder / "stopped-log.db"
    asyncio.run(_stopped_in_storage(str(stopped[0])))
    asyncio.run(_stopped_on_the_log(str(stopped[1])))
    return {
        "stopped-tracker": ["--storage-url", f"sqlite:///{stopped[0]}"],
        "stopped-unified": ["--saga-log-url", f"sqlite://{stopped[1]}"],
        "tracker": ["--storage-url", f"sqlite:///{sagas}"],
        "unified": ["--saga-log-url", f"sqlite://{log}"],
    }


@pytest.fixture(params=["tracker", "unified"])
def source(request, files) -> list[str]:
    return files[request.param]


def choreography_list(source: list[str], *args: str) -> str:
    result = CliRunner().invoke(cli, ["choreography", "list", *source, *args])
    assert result.exit_code == 0, result.output
    return result.output


def listed(source: list[str], *args: str) -> list[dict[str, Any]]:
    return json.loads(choreography_list(source, *args, "--json"))


def test_partially_committed_with_the_failed_participant(source):
    (row,) = listed(source, "--status", "partially_committed")
    assert row["correlation_id"] == "t-1"
    assert row["tenant_id"] == "default"
    assert row["status"] == "partially_committed"
    assert row["failed_participant"] == "shipping"
    assert row["failed_event_type"] == "payment.captured"
    assert "ship failed" in row["error"]
    assert row["stopped_at"]
    assert set(row) == {
        "correlation_id",
        "flow",
        "tenant_id",
        "status",
        "failed_participant",
        "failed_event_type",
        "error",
        "stopped_at",
        "open_stops",
    }
    assert row["open_stops"] == []


def test_the_table(source):
    header, line = choreography_list(source, "--status", "partially_committed").splitlines()
    assert header.split()[:4] == ["TRANSACTION", "FLOW", "TENANT", "STATUS"]
    assert line.split()[0] == "t-1"
    assert "shipping" in line.split()


def test_a_tenant_sees_only_its_own(source):
    rows = listed(source, "--status", "partially_committed", "--tenant", "acme")
    assert [(row["correlation_id"], row["tenant_id"]) for row in rows] == [("t-acme", "acme")]
    assert listed(source, "--status", "partially_committed", "--tenant", "globex") == []


def test_every_tenant_on_request(source):
    rows = listed(source, "--status", "partially_committed", "--all-tenants")
    assert sorted((row["correlation_id"], row["tenant_id"]) for row in rows) == [
        ("t-1", "default"),
        ("t-acme", "acme"),
    ]


def test_pages(source):
    (first,) = listed(source, "--status", "partially_committed", "--all-tenants", "--limit", "1")
    (second,) = listed(
        source, "--status", "partially_committed", "--all-tenants", "--limit", "1", "--offset", "1"
    )
    assert {first["correlation_id"], second["correlation_id"]} == {"t-1", "t-acme"}


def test_empty(source):
    assert choreography_list(source, "--status", "failed") == "Nothing found.\n"
    assert listed(source, "--status", "failed") == []


@pytest.mark.parametrize("kind", ["stopped-tracker", "stopped-unified"])
def test_forward_recovery_with_the_open_stop(files, kind):
    source = files[kind]
    (row,) = listed(source, "--status", "forward_recovery")
    assert row["correlation_id"] == "t-1"
    assert row["failed_participant"] == "shipping"
    assert row["failed_event_type"] == "payment.captured"
    assert row["error"] == "ConnectionError: ship failed (1)"
    assert row["stopped_at"]
    (stop_id,) = row["open_stops"]
    shown = CliRunner().invoke(cli, ["choreography", "status", "t-1", *source])
    assert "forward_recovery" in shown.output
    assert (
        "stopped: shipping on payment.captured (manual_intervention: "
        f"ConnectionError: ship failed (1)), stop {stop_id}"
    ) in shown.output


def test_a_source_is_required():
    result = CliRunner(env={"SAGAZ_STORAGE_URL": None, "SAGAZ_SAGA_LOG_URL": None}).invoke(
        cli, ["choreography", "list", "--status", "failed"]
    )
    assert result.exit_code == 2
    assert "--storage-url" in result.output


def test_an_invalid_tenant_is_refused(source):
    result = CliRunner().invoke(
        cli, ["choreography", "list", *source, "--status", "failed", "--tenant", "*"]
    )
    assert result.exit_code == 1
    assert "Invalid tenant id" in result.output
