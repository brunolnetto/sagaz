"""Webhook status records are cleaned up on PostgreSQL saga storage (#957).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``,
in a database of its own.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from sagaz.core.types import SagaStatus
from sagaz.integrations import webhook_status as ws

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_webhooks_{uuid4().hex[:8]}"

    def admin(sql: str) -> None:
        conn = psycopg2.connect(base)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()

    admin(f"CREATE DATABASE {name}")
    yield base.rsplit("/", 1)[0] + f"/{name}"
    admin(f"DROP DATABASE {name} WITH (FORCE)")


async def _trigger(correlation_id: str, saga_ids: list[str]) -> None:
    await ws.webhook_accepted(correlation_id, "orders")
    with patch("sagaz.core.triggers.fire_event", new=AsyncMock(return_value=saga_ids)):
        await ws.process_webhook(correlation_id, "orders", {})


async def test_finished_records_are_deleted_and_running_ones_kept(database_url):
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    ws._webhook_tracking.clear()
    async with PostgreSQLSagaStorage(database_url) as storage:
        with patch("sagaz.core.config.get_config", return_value=SimpleNamespace(storage=storage)):
            await _trigger("pg-done", ["pg-s1"])
            await storage.save_saga_state("pg-s1", "OrderSaga", SagaStatus.COMPLETED, [], {})
            await _trigger("pg-running", ["pg-s2"])
            await storage.save_saga_state("pg-s2", "OrderSaga", SagaStatus.EXECUTING, [], {})
            await _trigger("pg-none", [])

            assert await ws.cleanup_webhook_status(older_than=timedelta(hours=1)) == 0
            deleted = await ws.cleanup_webhook_status(older_than=timedelta(seconds=-60))

            assert deleted == 2
            left = await storage.list_sagas(saga_name=ws.WEBHOOK_RECORD_SAGA_NAME)
            assert [s["saga_id"] for s in left] == [f"{ws.WEBHOOK_RECORD_SAGA_NAME}:pg-running"]
            assert await storage.load_saga_state("pg-s1") is not None
    ws._webhook_tracking.clear()
