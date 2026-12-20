"""The PostgreSQL outbox hands a batch to the worker oldest first (#920).

``UPDATE ... RETURNING`` returns rows in no particular order, and the worker publishes one
saga's events in the order it gets them. Runs against the PostgreSQL container, or the
server in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

import pytest

from sagaz.core.outbox import OutboxConfig, OutboxWorker
from sagaz.core.outbox.types import OutboxEvent
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from tests.integration.test_choreography_stops_postgresql import _new_database
from tests.unit.core.outbox.test_worker_order import Broker

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture
async def storage(postgres_container):
    url, drop = _new_database(postgres_container)
    made = PostgreSQLOutboxStorage(url)
    await made.initialize()
    yield made
    await made.close()
    drop()


async def test_a_batch_is_claimed_and_published_in_the_order_written(storage):
    written = [(f"s-{n % 3}", f"e-{n:03}") for n in range(90)]
    events = [OutboxEvent(saga_id, event_type, {}) for saga_id, event_type in written]
    for event in events:
        await storage.insert(event)
    # Rewriting rows moves them in the table: their place no longer tells their order.
    for event in reversed(events[::2]):
        claimed = await storage.get_by_id(event.event_id)
        await storage.update_status(event.event_id, claimed.status, event=claimed)
    broker = Broker(delays={"e-000": 0.05, "e-010": 0.02}, fails={"e-004": 1})
    worker = OutboxWorker(storage, broker, OutboxConfig(batch_size=50, max_retries=5))
    for _ in range(4):
        await worker.process_batch()
    for saga_id in ("s-0", "s-1", "s-2"):
        assert broker.of(saga_id) == [kind for saga, kind in written if saga == saga_id]
