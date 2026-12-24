"""The 2.x ``consumer_inbox`` table of ``PostgreSQLOutboxStorage``, for the migration tests.

3.0 removed it (#700): consumers deduplicate in the saga log's ``saga_delivery``, and
``sagaz migrate unify`` copies the old rows there. The DDL is the 2.x one, before
tenancy (``CONSUMER_INBOX``) and after it (``TENANT_COLUMN``, ``TENANT_KEY``).
"""

from __future__ import annotations

from typing import Any

CONSUMER_INBOX = """
CREATE TABLE IF NOT EXISTS {schema}.consumer_inbox (
    event_id            UUID PRIMARY KEY,
    consumer_name       VARCHAR(255) NOT NULL,
    source_topic        VARCHAR(255) NOT NULL,
    event_type          VARCHAR(255) NOT NULL,
    payload             JSONB NOT NULL,
    consumed_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processing_duration_ms INTEGER
)
"""
TENANT_COLUMN = (
    "ALTER TABLE {schema}.consumer_inbox"
    " ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'"
)
TENANT_KEY = (
    "ALTER TABLE {schema}.consumer_inbox DROP CONSTRAINT consumer_inbox_pkey;"
    " ALTER TABLE {schema}.consumer_inbox ADD PRIMARY KEY (tenant_id, consumer_name, event_id)"
)
INSERT = (
    "INSERT INTO {schema}.consumer_inbox"
    " (event_id, consumer_name, source_topic, event_type, payload{tenant})"
    " VALUES ($1, $2, 'orders', 'OrderCreated', '{{}}'::jsonb{tenant_value})"
)


async def create(conn: Any, schema: str, *, tenancy: bool = True) -> None:
    """Create a 2.x ``consumer_inbox`` in *schema*, with or without its tenant column."""
    await conn.execute(CONSUMER_INBOX.format(schema=schema))
    if tenancy:
        await conn.execute(TENANT_COLUMN.format(schema=schema))
        await conn.execute(TENANT_KEY.format(schema=schema))


async def insert(
    conn: Any, schema: str, consumer: str, event_id: str, tenant: str | None = None
) -> None:
    """Record that *consumer* processed *event_id*, as a 2.x inbox did."""
    if tenant is None:
        await conn.execute(
            INSERT.format(schema=schema, tenant="", tenant_value=""), event_id, consumer
        )
    else:
        sql = INSERT.format(schema=schema, tenant=", tenant_id", tenant_value=", $3")
        await conn.execute(sql, event_id, consumer, tenant)
