"""PostgreSQL snapshots are encrypted at rest when keys are configured (#947)."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from sagaz.core.replay import ReplayResult, ReplayStatus, SagaSnapshot, SnapshotKeyMissingError

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("cryptography")

from sagaz.core.storage.backends.postgresql.snapshot import PostgreSQLSnapshotStorage  # noqa: E402
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

SECRET = "4532-1234-5678-9010"


@pytest.fixture
def url(postgres_container):
    return postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )


@pytest.fixture
async def storages(url):
    opened = []

    def make(encryption: SnapshotEncryption | None) -> PostgreSQLSnapshotStorage:
        store = PostgreSQLSnapshotStorage(
            connection_string=url, pool_min_size=1, pool_max_size=2, encryption=encryption
        )
        opened.append(store)
        return store

    yield make
    for store in opened:
        await store.close()


def snapshot() -> SagaSnapshot:
    return SagaSnapshot.create(
        saga_id=uuid4(),
        saga_name="order",
        step_name="charge",
        step_index=1,
        status="executing",
        context={"card": SECRET},
        completed_steps=["reserve"],
    )


async def test_the_context_column_holds_only_ciphertext(storages, url):
    keys = SnapshotEncryption({"k1": os.urandom(32)})
    storage = storages(keys)
    saved = snapshot()
    await storage.save_snapshot(saved)

    conn = await asyncpg.connect(url)
    try:
        raw = await conn.fetchval(
            "SELECT context::text FROM saga_snapshots WHERE snapshot_id = $1", saved.snapshot_id
        )
    finally:
        await conn.close()
    assert "__sagaz_encrypted__" in raw
    assert SECRET not in raw

    assert (await storage.get_snapshot(saved.snapshot_id)).context == {"card": SECRET}
    assert (await storage.get_latest_snapshot(saved.saga_id)).context == {"card": SECRET}
    with pytest.raises(SnapshotKeyMissingError):
        await storages(None).get_snapshot(saved.snapshot_id)


async def test_plaintext_rows_and_replay_logs(storages):
    plain = snapshot()
    await storages(None).save_snapshot(plain)

    storage = storages(SnapshotEncryption({"k1": os.urandom(32)}))
    assert (await storage.get_snapshot(plain.snapshot_id)).context == {"card": SECRET}

    result = ReplayResult(
        replay_id=uuid4(),
        original_saga_id=plain.saga_id,
        new_saga_id=uuid4(),
        checkpoint_step="charge",
        replay_status=ReplayStatus.SUCCESS,
        context_override={"card": SECRET},
    )
    await storage.save_replay_log(result)
    log = await storage.get_replay_log(result.replay_id)
    assert log["context_override"] == {"card": SECRET}
