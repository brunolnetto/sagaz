"""``sagaz saga list``, ``sagaz choreography list`` and the waiting-saga count on a real
PostgreSQL (#674).

They run as an ordinary role (no superuser, no BYPASSRLS), so a tenant's listing proves
row-level security and the explicit tenant filter agree, and ``--all-tenants`` and the
gauge's system-scope count prove the system scope passes them.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli
from sagaz.core.storage.backends.postgresql._saga_maintenance import _ATTENTION_SUMMARY
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus
from tests.unit.cli._stopped_sagas import record
from tests.unit.core.storage.backends import _saga_attention_scenarios as scenarios

pytestmark = pytest.mark.integration

asyncpg = pytest.importorskip("asyncpg")


def _storage(url):
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    return PostgreSQLSagaStorage(url, pool_min_size=1, pool_max_size=2)


@pytest.fixture
async def storage(app_role_url):
    async with _storage(app_role_url) as s:
        yield s


async def listed(command: str, url: str, *args: str) -> list[dict]:
    """The command's JSON rows; it runs its own event loop, so in a thread."""
    arguments = [command, "list", "--storage-url", url, *args, "--json"]
    result = await asyncio.to_thread(CliRunner().invoke, cli, arguments)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_attention_summary(scenario, storage):
    await scenario(storage)


async def test_the_count_reads_the_waiting_saga_index(storage, isolated_postgres_url):
    conn = await asyncpg.connect(isolated_postgres_url)
    try:
        await conn.execute("SET enable_seqscan = off")  # a tiny table is scanned otherwise
        plan = await conn.fetch(
            "EXPLAIN " + _ATTENTION_SUMMARY.format(condition="TRUE"), r"\_\_sagaz\_%"
        )
    finally:
        await conn.close()
    assert "idx_sagas_waiting" in " ".join(row[0] for row in plan)


async def test_saga_list(storage, app_role_url):
    await record(storage=storage)
    rows = await listed("saga", app_role_url, "--status", "partially_committed")
    assert sorted(row["saga_id"] for row in rows) == ["p-1", "p-2"]
    assert {(row["failed_step"], row["tenant_id"]) for row in rows} == {("ship", "default")}
    (stopped,) = await listed(
        "saga", app_role_url, "--status", "forward_recovery", "--tenant", "acme"
    )
    assert (stopped["saga_id"], stopped["tenant_id"]) == ("f-acme", "acme")
    everyone = await listed("saga", app_role_url, "--status", "forward_recovery", "--all-tenants")
    assert sorted(row["saga_id"] for row in everyone) == ["f-1", "f-acme"]
    page = await listed("saga", app_role_url, "--status", "partially_committed", "--offset", "1")
    assert len(page) == 1
    assert await listed("saga", app_role_url, "--status", "compensating") == []


async def test_choreography_list(storage, app_role_url):
    from sagaz.choreography import TransactionStatus

    for tenant, correlation_id in (("default", "t-1"), ("acme", "t-2")):
        status = TransactionStatus(
            correlation_id,
            tenant_id=tenant,
            status="partially_committed",
            failure={"participant": "shipping", "failed_event_type": "e", "reason": "boom"},
        )
        with tenant_scope(tenant):
            await storage.save_saga_state(
                correlation_id, "choreography", SagaStatus.PARTIALLY_COMMITTED, [], status.to_dict()
            )
    (row,) = await listed("choreography", app_role_url, "--status", "partially_committed")
    assert (row["correlation_id"], row["failed_participant"]) == ("t-1", "shipping")
    rows = await listed(
        "choreography", app_role_url, "--status", "partially_committed", "--all-tenants"
    )
    assert sorted(row["correlation_id"] for row in rows) == ["t-1", "t-2"]
    assert await listed("saga", app_role_url, "--status", "partially_committed") == []


async def test_saga_list_on_the_unified_log(app_role_url):
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    log = PostgreSQLSagaLogStore(app_role_url)
    try:
        await record(log=log)
    finally:
        await log.close()
    arguments = ["saga", "list", "--saga-log-url", app_role_url, "--json"]
    result = await asyncio.to_thread(
        CliRunner().invoke, cli, [*arguments, "--status", "partially_committed"]
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert sorted(row["saga_id"] for row in rows) == ["p-1", "p-2"]
    assert {row["failed_step"] for row in rows} == {"ship"}
    result = await asyncio.to_thread(
        CliRunner().invoke, cli, [*arguments, "--status", "forward_recovery", "--all-tenants"]
    )
    assert sorted(row["saga_id"] for row in json.loads(result.output)) == ["f-1", "f-acme"]
