"""``saga_attention_summary`` scenarios shared by the saga storage backend tests (#674).

Each backend test gives an empty storage; the PostgreSQL one runs them as an ordinary
role, so the system-scope count also proves it passes row-level security.
"""

from __future__ import annotations

from typing import Any

from sagaz.core.storage._saga_attention import SagaAttentionRow
from sagaz.core.tenant import system_scope, tenant_scope
from sagaz.core.types import SagaStatus

#: (tenant, saga id, saga name, status)
SAGAS = [
    ("default", "o-1", "order", SagaStatus.PARTIALLY_COMMITTED),
    ("default", "o-2", "order", SagaStatus.PARTIALLY_COMMITTED),
    ("default", "o-3", "order", SagaStatus.FORWARD_RECOVERY),
    ("default", "o-4", "order", SagaStatus.ROLLED_BACK),  # nothing to do: not counted
    ("default", "o-5", "order", SagaStatus.EXECUTING),
    ("default", "c-1", "choreography", SagaStatus.PARTIALLY_COMMITTED),  # a tracker record
    ("default", "r-1", "__sagaz_tenant_registry", SagaStatus.PARTIALLY_COMMITTED),  # reserved
    ("acme", "p-1", "payment", SagaStatus.FORWARD_RECOVERY),
    ("acme", "o-1", "order", SagaStatus.PARTIALLY_COMMITTED),  # same id, another tenant
]


async def populate(storage: Any) -> None:
    for tenant, saga_id, name, status in SAGAS:
        with tenant_scope(tenant):
            await storage.save_saga_state(saga_id, name, status, [], {})


async def every_tenant_in_the_system_scope(storage: Any) -> None:
    await populate(storage)
    with system_scope():
        rows = await storage.saga_attention_summary()
    assert rows == [
        SagaAttentionRow("choreography", "partially_committed", 1),
        SagaAttentionRow("order", "forward_recovery", 1),
        SagaAttentionRow("order", "partially_committed", 3),
        SagaAttentionRow("payment", "forward_recovery", 1),
    ]


async def one_tenant_in_its_scope(storage: Any) -> None:
    await populate(storage)
    with tenant_scope("acme"):
        rows = await storage.saga_attention_summary()
    assert rows == [
        SagaAttentionRow("order", "partially_committed", 1),
        SagaAttentionRow("payment", "forward_recovery", 1),
    ]


async def a_saga_leaves_the_count_with_its_record(storage: Any) -> None:
    await populate(storage)
    with tenant_scope("acme"):
        await storage.delete_saga_state("p-1")
        assert await storage.saga_attention_summary() == [
            SagaAttentionRow("order", "partially_committed", 1)
        ]


async def empty_storage_has_no_rows(storage: Any) -> None:
    with system_scope():
        assert await storage.saga_attention_summary() == []


SCENARIOS = [
    every_tenant_in_the_system_scope,
    one_tenant_in_its_scope,
    a_saga_leaves_the_count_with_its_record,
    empty_storage_has_no_rows,
]
