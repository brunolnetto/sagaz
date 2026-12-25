"""``sagaz choreography status`` against a SQLite saga log (#56, ADR-041)."""

from __future__ import annotations

import asyncio
import json

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit.test_choreography_compensation import Stack


@pytest.fixture
def log_url(tmp_path):
    path = tmp_path / "choreography.db"

    async def record() -> None:
        async with SQLiteSagaLogStore(str(path)) as log:
            async with Stack(saga_log=log) as stack:
                await stack.orders.begin(
                    "order.created", {"order_id": "o-1"}, correlation_id="ok", tenant="acme"
                )
                await stack.orders.begin(
                    "order.created",
                    {"order_id": "o-2", "amount": 500},
                    correlation_id="bad",
                    tenant="acme",
                )
                await stack.settle()

    asyncio.run(record())
    return f"sqlite://{path}"


def _status(*args):
    return CliRunner().invoke(cli, ["choreography", "status", *args])


def test_completed_transaction(log_url):
    result = _status("ok", "--tenant", "acme", "--saga-log-url", log_url)
    assert result.exit_code == 0, result.output
    assert "Transaction ok (tenant acme): completed" in result.output
    assert "failed:" not in result.output


def test_compensated_transaction_shows_failure_and_compensations(log_url):
    result = _status("bad", "--tenant", "acme", "--saga-log-url", log_url, "--events")
    assert result.exit_code == 0, result.output
    assert "Transaction bad (tenant acme): rolled_back" in result.output
    assert "failed: payments on inventory.reserved (ValueError: card declined)" in result.output
    assert "compensated by inventory: order.created" in result.output
    assert "compensated by shipping: nothing to undo" in result.output
    assert "choreography.compensate" in result.output  # --events lists them


def test_json_output(log_url):
    result = _status("bad", "--tenant", "acme", "--saga-log-url", log_url, "--json")
    data = json.loads(result.output)
    assert data["status"] == "rolled_back"
    assert data["failure"]["participant"] == "payments"


def test_other_tenants_and_unknown_ids_are_not_found(log_url):
    for args in (("ok",), ("missing", "--tenant", "acme")):
        result = _status(*args, "--saga-log-url", log_url)
        assert result.exit_code == 1
        assert "No choreographed transaction" in result.output


def test_compensation_failures_are_shown():
    from sagaz.choreography import TransactionStatus
    from sagaz.cli.choreography import _describe

    status = TransactionStatus(
        "t",
        status="failed",
        failure={"participant": "p", "failed_event_type": "e", "reason": "boom"},
        compensated_by={"inventory": {"undone": [], "failed": ["order.created"]}},
    )
    assert "compensation failed for order.created" in "\n".join(_describe(status))


def test_stall_after(tmp_path):
    """An executing transaction with no recent event is reported as stalled (#449)."""
    path = tmp_path / "stalled.db"

    async def record() -> None:
        async with SQLiteSagaLogStore(str(path)) as log:
            async with Stack(saga_log=log) as stack:  # nothing relayed: it waits
                await stack.orders.begin("order.created", {"order_id": "o"}, correlation_id="idle")

    asyncio.run(record())
    url = f"sqlite://{path}"
    assert "idle (tenant default): executing" in _status("idle", "--saga-log-url", url).output
    result = _status("idle", "--saga-log-url", url, "--stall-after", "0")
    assert "idle (tenant default): stalled" in result.output


def test_the_storage_url_is_gone(log_url):
    """3.0 removed the tracker's saga records, and ``--storage-url`` with them."""
    result = _status("ok", "--storage-url", log_url)
    assert result.exit_code == 2
    assert "--storage-url" in result.output
    assert "--saga-log-url" in _status("ok").output  # the option that is missing
