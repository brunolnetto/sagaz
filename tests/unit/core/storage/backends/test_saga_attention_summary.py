"""``saga_attention_summary`` of the memory and SQLite saga storages (#674).

The PostgreSQL storage runs the same scenarios in
tests/integration/test_saga_list_postgresql.py.
"""

from __future__ import annotations

import pytest

from sagaz.core.storage._saga_attention import SagaAttentionRow, count_waiting
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from tests.unit.core.storage.backends import _saga_attention_scenarios as scenarios

pytest.importorskip("aiosqlite")

from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage  # noqa: E402


@pytest.fixture
async def sqlite_storage():
    async with SQLiteSagaStorage() as storage:
        yield storage


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_memory(scenario):
    await scenario(InMemorySagaStorage())


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_sqlite(scenario, sqlite_storage):
    await scenario(sqlite_storage)


async def test_the_sqlite_count_reads_an_index_not_the_table(sqlite_storage):
    from sagaz.core.storage.backends.sqlite._saga_maintenance import _ATTENTION_SUMMARY

    conn = await sqlite_storage._get_connection()
    cursor = await conn.execute(
        "EXPLAIN QUERY PLAN " + _ATTENTION_SUMMARY.format(clause=""), (r"\_\_sagaz\_%",)
    )
    plan = " ".join(str(row["detail"]) for row in await cursor.fetchall())
    # idx_sagas_waiting or idx_sagas_status, as the planner prefers: never a full scan.
    assert "USING INDEX" in plan or "USING COVERING INDEX" in plan, plan
    assert "SCAN sagas" not in plan.replace("SCAN sagas USING", ""), plan


def test_count_waiting_groups_and_leaves_out_the_rest():
    rows = count_waiting(
        [
            ("b", "forward_recovery"),
            ("a", "partially_committed"),
            ("a", "partially_committed"),
            ("a", "failed"),
            ("__sagaz_versions", "partially_committed"),
        ]
    )
    assert rows == [
        SagaAttentionRow("a", "partially_committed", 2),
        SagaAttentionRow("b", "forward_recovery", 1),
    ]
