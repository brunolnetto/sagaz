"""``saga_idle_summary`` scenarios shared by the saga storage backend tests (#734).

Each backend test gives an empty storage and ``age``, a coroutine that moves a saga's
``updated_at`` back by some seconds (each backend stores it its own way).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from sagaz.core.storage._saga_idle import SagaIdleRow
from sagaz.core.tenant import system_scope, tenant_scope
from sagaz.core.types import SagaStatus

#: ``age(storage, tenant_id, saga_id, seconds)``
Age = Callable[[Any, str, str, float], Awaitable[None]]

#: (tenant, saga id, saga name, status, seconds since it progressed)
SAGAS = [
    ("default", "o-1", "order", SagaStatus.EXECUTING, 600),
    ("default", "o-2", "order", SagaStatus.EXECUTING, 10),
    ("default", "o-3", "order", SagaStatus.COMPENSATING, 50),
    ("default", "o-4", "order", SagaStatus.COMPLETED, 9999),  # ended: not active
    ("default", "r-1", "__sagaz_tenant_registry", SagaStatus.EXECUTING, 9999),  # reserved
    ("acme", "p-1", "payment", SagaStatus.EXECUTING, 400),
]


async def populate(storage: Any, age: Age) -> None:
    for tenant, saga_id, name, status, seconds in SAGAS:
        with tenant_scope(tenant):
            await storage.save_saga_state(saga_id, name, status, [], {})
        await age(storage, tenant, saga_id, seconds)


def _rounded(rows: list[SagaIdleRow]) -> list[tuple[str, str, int, int]]:
    """Rows with the idle time rounded to the 10 s the test takes at most."""
    return [(r.saga_name, r.status, round(r.max_idle_seconds, -1), r.stalled) for r in rows]


async def summary_per_name_and_status(storage: Any, age: Age) -> None:
    await populate(storage, age)
    rows = await storage.saga_idle_summary(300)
    assert all(isinstance(row, SagaIdleRow) for row in rows)
    # The current (default) tenant only; completed and reserved sagas are left out.
    assert _rounded(rows) == [("order", "compensating", 50, 0), ("order", "executing", 600, 1)]


async def system_scope_spans_tenants(storage: Any, age: Age) -> None:
    await populate(storage, age)
    with system_scope():
        rows = await storage.saga_idle_summary(300)
    assert _rounded(rows) == [
        ("order", "compensating", 50, 0),
        ("order", "executing", 600, 1),
        ("payment", "executing", 400, 1),
    ]
    with tenant_scope("acme"):
        assert _rounded(await storage.saga_idle_summary(300)) == [("payment", "executing", 400, 1)]


async def stall_after_sets_the_stalled_count(storage: Any, age: Age) -> None:
    await populate(storage, age)
    with system_scope():
        everything = await storage.saga_idle_summary(0)
        nothing = await storage.saga_idle_summary(100_000)
    assert [r.stalled for r in everything] == [1, 2, 1]
    assert [r.stalled for r in nothing] == [0, 0, 0]
    assert [r.max_idle_seconds for r in nothing] == pytest.approx(
        [r.max_idle_seconds for r in everything], abs=5
    )


async def progress_resets_the_idle_time(storage: Any, age: Age) -> None:
    await populate(storage, age)
    await storage.save_saga_state("o-1", "order", SagaStatus.EXECUTING, [], {"step": 2})
    rows = await storage.saga_idle_summary(300)
    executing = next(r for r in rows if r.status == "executing")
    assert (round(executing.max_idle_seconds, -1), executing.stalled) == (10, 0)


async def empty_storage_has_no_rows(storage: Any) -> None:
    with system_scope():
        assert await storage.saga_idle_summary(300) == []


SCENARIOS = [
    summary_per_name_and_status,
    system_scope_spans_tenants,
    stall_after_sets_the_stalled_count,
    progress_resets_the_idle_time,
]
