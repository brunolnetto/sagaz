"""``saga_idle_summary`` and ``saga_attention_summary`` scenarios of every saga log (#630).

Shared by the unit tests (memory, SQLite, fakeredis, encrypted) and the PostgreSQL and
Redis integration tests. Each takes an empty store.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sagaz.core.storage._saga_attention import SagaAttentionRow
from sagaz.core.storage.saga_log import Activity, Coordination, LogWrite, Transaction
from sagaz.core.tenant import system_scope, tenant_scope

FLOW = "summary_order"


def ago(seconds: float) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


async def put(store, tenant, tid, status, *, idle, flow=FLOW, choreographed=False, step=None):
    """Write a transaction last updated *idle* seconds ago; *step*: an activity's age."""
    coordination = Coordination.CHOREOGRAPHED if choreographed else Coordination.ORCHESTRATED
    t = Transaction(tid, flow, coordination, status=status, started_at=ago(idle + 10),
                    updated_at=ago(idle))  # fmt: skip
    activities = []
    if step is not None:
        activities.append(Activity(tid, "reserve", "orchestrator", "reserve",
                                   status="completed", started_at=ago(step + 1),
                                   ended_at=ago(step)))  # fmt: skip
    with tenant_scope(tenant):
        await store.write(LogWrite(transaction=t, activities=activities))


def rounded(rows):
    return [(r.saga_name, r.status, round(r.max_idle_seconds, -2), r.stalled) for r in rows]


async def idle_rows_per_flow_and_status_across_tenants(store):
    await put(store, "default", "t-1", "executing", idle=900)
    # Its status changed long ago, but a step finished 100 s ago: not stalled.
    await put(store, "acme", "t-2", "executing", idle=1000, step=100)
    await put(store, "acme", "t-3", "compensating", idle=20)
    await put(store, "acme", "t-4", "completed", idle=5000)
    await put(store, "acme", "t-5", "executing", idle=5000, choreographed=True)
    await put(store, "acme", "t-6", "executing", idle=5000, flow="__sagaz_record__")

    with system_scope():
        rows = await store.saga_idle_summary(300)
    assert rounded(rows) == [(FLOW, "compensating", 0, 0), (FLOW, "executing", 900, 1)]

    with tenant_scope("acme"):
        rows = await store.saga_idle_summary(300)
    assert rounded(rows) == [(FLOW, "compensating", 0, 0), (FLOW, "executing", 100, 0)]
    assert rows[1].max_idle_seconds == pytest.approx(100, abs=5)


async def attention_rows_count_the_waiting_orchestrated_sagas(store):
    await put(store, "default", "t-1", "partially_committed", idle=10)
    await put(store, "acme", "t-1", "partially_committed", idle=10)
    await put(store, "acme", "t-2", "forward_recovery", idle=10)
    await put(store, "acme", "t-3", "completed", idle=10)
    await put(store, "acme", "t-4", "partially_committed", idle=10, choreographed=True)
    await put(store, "acme", "t-5", "forward_recovery", idle=10, flow="__sagaz_record__")

    with system_scope():
        rows = await store.saga_attention_summary()
    assert rows == [
        SagaAttentionRow(FLOW, "forward_recovery", 1),
        SagaAttentionRow(FLOW, "partially_committed", 2),
    ]
    with tenant_scope("default"):
        assert await store.saga_attention_summary() == [
            SagaAttentionRow(FLOW, "partially_committed", 1)
        ]


async def an_empty_log_has_no_rows(store):
    with system_scope():
        assert await store.saga_idle_summary(0) == []
        assert await store.saga_attention_summary() == []


SCENARIOS = (
    idle_rows_per_flow_and_status_across_tenants,
    attention_rows_count_the_waiting_orchestrated_sagas,
    an_empty_log_has_no_rows,
)
