"""``saga_idle_summary`` of the memory and SQLite saga storages (#734).

The PostgreSQL storage runs the same scenarios in
tests/integration/test_saga_idle_postgresql.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sagaz.core.storage._saga_idle import SagaIdleRow, summarize
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from tests.unit.core.storage.backends import _saga_idle_scenarios as scenarios

pytest.importorskip("aiosqlite")

from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage  # noqa: E402


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


async def age_memory(storage, tenant, saga_id, seconds):
    storage._partitions[tenant][saga_id]["updated_at"] = _ago(seconds)


async def age_sqlite(storage, tenant, saga_id, seconds):
    conn = await storage._get_connection()
    await conn.execute(
        "UPDATE sagas SET updated_at = ? WHERE tenant_id = ? AND saga_id = ?",
        (_ago(seconds), tenant, saga_id),
    )
    await conn.commit()


@pytest.fixture
async def sqlite_storage():
    async with SQLiteSagaStorage() as storage:
        yield storage


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_memory(scenario):
    await scenario(InMemorySagaStorage(), age_memory)


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_sqlite(scenario, sqlite_storage):
    await scenario(sqlite_storage, age_sqlite)


async def test_empty_storages_have_no_rows(sqlite_storage):
    await scenarios.empty_storage_has_no_rows(InMemorySagaStorage())
    await scenarios.empty_storage_has_no_rows(sqlite_storage)


async def test_the_sqlite_poll_reads_an_index_not_the_table(sqlite_storage):
    conn = await sqlite_storage._get_connection()
    cursor = await conn.execute(
        "EXPLAIN QUERY PLAN SELECT saga_name, status, MIN(updated_at) FROM sagas"
        " WHERE status IN ('executing', 'compensating') GROUP BY saga_name, status"
    )
    plan = " ".join(str(row["detail"]) for row in await cursor.fetchall())
    # idx_sagas_active or idx_sagas_status, as the planner prefers: never a full scan.
    assert "USING" in plan, plan
    assert "INDEX" in plan, plan
    assert "SCAN sagas" not in plan.replace("SCAN sagas USING", ""), plan


def test_summarize_groups_and_counts():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rows = summarize(
        [
            ("b", "executing", now - timedelta(seconds=30)),
            ("a", "executing", now - timedelta(seconds=500)),
            ("a", "executing", now - timedelta(seconds=100)),
            ("a", "compensating", now + timedelta(seconds=1)),  # a clock ahead: 0, not < 0
        ],
        now,
        stall_after=60,
    )
    assert rows == [
        SagaIdleRow("a", "compensating", 0.0, 0),
        SagaIdleRow("a", "executing", 500.0, 2),
        SagaIdleRow("b", "executing", 30.0, 0),
    ]
