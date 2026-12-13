"""``OutboxStorage.get_backlog`` agrees across the outbox backends (#736).

The outbox worker's health poll sets ``sagaz_outbox_lag_seconds``,
``sagaz_dlq_oldest_message_age_seconds`` and ``sagaz_dlq_depth`` from it, so every
backend must answer the same: the oldest pending event's ``created_at``, the dead
letter queue's size, and when its oldest event entered it (``dead_letter_at``,
else ``created_at``), across tenants in the system scope. Redis runs on the
in-process fake; PostgreSQL on the container or ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sagaz.core.outbox.types import OutboxEvent, OutboxStatus
from sagaz.core.storage.interfaces.outbox import OutboxBacklog, OutboxStorage
from sagaz.core.tenant import system_scope, tenant_scope

BACKENDS = ["memory", "sqlite", "redis", pytest.param("postgresql", marks=pytest.mark.integration)]

HOUR_AGO = datetime.now(UTC) - timedelta(hours=1)
DAY_AGO = datetime.now(UTC) - timedelta(days=1)


async def _make(name: str, request, tmp_path) -> OutboxStorage:
    if name == "memory":
        from sagaz.core.storage.backends.memory.outbox import InMemoryOutboxStorage

        return InMemoryOutboxStorage()
    if name == "sqlite":
        from sagaz.core.storage.backends.sqlite.outbox import SQLiteOutboxStorage

        return SQLiteOutboxStorage(db_path=str(tmp_path / "outbox.db"))
    if name == "redis":
        from tests.unit.core.storage.backends._fake_redis import fake_redis_outbox

        return await fake_redis_outbox()
    dsn = request.getfixturevalue("postgres_connection_string")
    if not dsn:
        pytest.skip("PostgreSQL not available")
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

    return PostgreSQLOutboxStorage(connection_string=dsn, pool_min_size=1, pool_max_size=2)


@pytest.fixture(params=BACKENDS)
async def storage(request, tmp_path):
    storage = await _make(request.param, request, tmp_path)
    initialize = getattr(storage, "initialize", None)
    if callable(initialize):
        await initialize()
    if request.param == "postgresql":
        async with storage._pool.acquire() as conn:
            await conn.execute("TRUNCATE saga_outbox")
    yield storage
    await storage.close()


async def _insert(storage, *, created_at=None, tenant="default") -> OutboxEvent:
    event = OutboxEvent(saga_id="s", event_type="Evt", payload={}, tenant_id=tenant)
    if created_at is not None:
        event.created_at = created_at
    with tenant_scope(tenant):
        return await storage.insert(event)


async def _dead_letter(storage, *, at=None, created_at=None, tenant="default") -> OutboxEvent:
    event = await _insert(storage, created_at=created_at, tenant=tenant)
    event.dead_letter_at = at
    event.dead_letter_reason = "boom"
    with tenant_scope(tenant):
        return await storage.update_status(
            event.event_id, OutboxStatus.DEAD_LETTER, error_message="boom", event=event
        )


async def _backlog(storage) -> OutboxBacklog:
    with system_scope():
        backlog = await storage.get_backlog()
    assert isinstance(backlog, OutboxBacklog)
    return backlog


def _close(actual: datetime | None, expected: datetime) -> bool:
    return actual is not None and abs((actual - expected).total_seconds()) < 1


async def test_an_empty_outbox_has_no_backlog(storage):
    assert await _backlog(storage) == OutboxBacklog()


async def test_the_oldest_pending_event_is_reported(storage):
    # In creation order: Redis reports the head of its queue (see _outbox_backlog).
    await _insert(storage, created_at=HOUR_AGO)
    await _insert(storage)
    backlog = await _backlog(storage)
    assert _close(backlog.oldest_pending_at, HOUR_AGO)
    assert backlog.dead_letter_count == 0
    assert backlog.oldest_dead_letter_at is None


async def test_dead_letters_are_counted_with_their_oldest_entry(storage):
    await _dead_letter(storage, at=DAY_AGO)
    await _dead_letter(storage, at=HOUR_AGO)
    backlog = await _backlog(storage)
    assert backlog.dead_letter_count == 2
    assert _close(backlog.oldest_dead_letter_at, DAY_AGO)
    assert backlog.oldest_pending_at is None


async def test_replayed_and_purged_dead_letters_leave_the_count(storage):
    first = await _dead_letter(storage, at=DAY_AGO)
    await _dead_letter(storage, at=HOUR_AGO)
    await _dead_letter(storage, at=HOUR_AGO)

    await storage.requeue_dead_letter_event(first.event_id)
    backlog = await _backlog(storage)
    assert backlog.dead_letter_count == 2
    assert _close(backlog.oldest_dead_letter_at, HOUR_AGO)
    assert backlog.oldest_pending_at is not None  # the replayed event is pending again

    with system_scope():
        await storage.purge_dead_letter_events()
    backlog = await _backlog(storage)
    assert backlog.dead_letter_count == 0
    assert backlog.oldest_dead_letter_at is None


async def test_the_system_scope_spans_every_tenant(storage):
    await _insert(storage, created_at=HOUR_AGO, tenant="acme")
    await _dead_letter(storage, at=DAY_AGO, tenant="globex")
    await _dead_letter(storage, at=HOUR_AGO)
    backlog = await _backlog(storage)
    assert _close(backlog.oldest_pending_at, HOUR_AGO)
    assert backlog.dead_letter_count == 2
    assert _close(backlog.oldest_dead_letter_at, DAY_AGO)

    with tenant_scope("acme"):
        mine = await storage.get_backlog()
    assert mine is not None
    assert mine.dead_letter_count == 0


async def test_a_dead_letter_without_a_timestamp_ages_from_its_creation(storage):
    """Rows written before ``dead_letter_at`` existed (memory and SQL backends)."""
    if not hasattr(storage, "_events") and not hasattr(storage, "_get_connection"):
        pytest.skip("only the memory and SQLite backends store such rows directly")
    event = await _dead_letter(storage, at=HOUR_AGO, created_at=DAY_AGO)
    if hasattr(storage, "_events"):
        storage._events[event.event_id].dead_letter_at = None
    else:
        conn = await storage._get_connection()
        await conn.execute("UPDATE outbox_events SET dead_letter_at = NULL")
        await conn.commit()
    assert _close((await _backlog(storage)).oldest_dead_letter_at, DAY_AGO)


async def test_a_custom_backend_reports_nothing_by_default():
    from sagaz.core.storage.interfaces._outbox_defaults import _OutboxStorageDefaults

    assert await _OutboxStorageDefaults().get_backlog() is None
