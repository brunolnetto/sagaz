"""``sagaz saga list``, ``sagaz choreography list`` (both on the saga log) and the
waiting-saga count on a real PostgreSQL (#674).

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


async def test_choreography_list(app_role_url):
    from sagaz.core.storage.saga_log import Coordination, LogWrite, Transaction
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
    from tests.unit.test_choreography_pivot import Run, Shop

    log = PostgreSQLSagaLogStore(app_role_url)
    try:  # t-1 fails after its pivot; t-2, another tenant's, is a bare row
        assert await Run(Shop(fails="ship"), saga_log=log).go() == "partially_committed"
        other = Transaction(
            "t-2",
            "orders",
            Coordination.CHOREOGRAPHED,
            status="partially_committed",
            tenant_id="acme",
        )
        with tenant_scope("acme"):
            await log.write(LogWrite(transaction=other))
    finally:
        await log.close()
    arguments = ["choreography", "list", "--saga-log-url", app_role_url, "--json"]
    result = await asyncio.to_thread(
        CliRunner().invoke, cli, [*arguments, "--status", "partially_committed"]
    )
    assert result.exit_code == 0, result.output
    (row,) = json.loads(result.output)
    assert (row["correlation_id"], row["failed_participant"]) == ("t-1", "shipping")
    result = await asyncio.to_thread(
        CliRunner().invoke, cli, [*arguments, "--status", "partially_committed", "--all-tenants"]
    )
    assert result.exit_code == 0, result.output
    assert sorted(row["correlation_id"] for row in json.loads(result.output)) == ["t-1", "t-2"]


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
