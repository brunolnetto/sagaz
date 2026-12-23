"""Snapshots and replay logs are encrypted at rest, in every backend (#947)."""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.replay import (
    ReplayResult,
    ReplayStatus,
    SagaSnapshot,
    SnapshotDecryptionError,
    SnapshotKeyMissingError,
)
from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage
from sagaz.core.storage.snapshot_encryption import ENV_VAR, SnapshotEncryption

pytest.importorskip("cryptography")

SECRET = "4532-1234-5678-9010"
OLD_KEY = os.urandom(32)
NEW_KEY = os.urandom(32)


def b64(key: bytes) -> str:
    return base64.b64encode(key).decode()


@pytest.fixture(autouse=True)
def _no_env_keys(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)


def keys(*pairs: tuple[str, bytes]) -> SnapshotEncryption:
    return SnapshotEncryption(dict(pairs))


def snapshot(saga_id=None, step="charge", at: datetime | None = None) -> SagaSnapshot:
    return (
        SagaSnapshot.create(
            saga_id=saga_id or uuid4(),
            saga_name="order",
            step_name=step,
            step_index=1,
            status="executing",
            context={"card": SECRET, "amount": 42},
            completed_steps=["reserve"],
        )
        if at is None
        else SagaSnapshot(
            snapshot_id=uuid4(),
            saga_id=saga_id or uuid4(),
            saga_name="order",
            step_name=step,
            step_index=1,
            status="executing",
            context={"card": SECRET, "amount": 42},
            completed_steps=["reserve"],
            created_at=at,
        )
    )


def replay(saga_id) -> ReplayResult:
    return ReplayResult(
        replay_id=uuid4(),
        original_saga_id=saga_id,
        new_saga_id=uuid4(),
        checkpoint_step="charge",
        replay_status=ReplayStatus.SUCCESS,
        context_override={"card": SECRET},
    )


# -- the keys ---------------------------------------------------------------------------


class TestSnapshotEncryption:
    def test_the_first_key_encrypts_and_every_key_is_listed(self):
        encryption = SnapshotEncryption.from_spec(f"new:{b64(NEW_KEY)}, old:{b64(OLD_KEY)}")
        assert encryption.key_id == "new"
        assert encryption.key_ids == ["new", "old"]

    def test_a_bare_key_is_key_id_1(self):
        assert SnapshotEncryption.from_spec(b64(NEW_KEY)).key_id == "1"

    def test_keys_may_be_raw_bytes_or_base64(self):
        assert SnapshotEncryption({"a": NEW_KEY, "b": b64(OLD_KEY)}).key_ids == ["a", "b"]

    def test_from_env_reads_the_variable(self):
        assert SnapshotEncryption.from_env({}) is None
        encryption = SnapshotEncryption.from_env({ENV_VAR: f"k:{b64(NEW_KEY)}"})
        assert encryption is not None
        assert encryption.key_id == "k"

    @pytest.mark.parametrize("spec", ["k:not-base64!", f"k:{b64(b'short')}", " , "])
    def test_a_bad_key_is_refused_naming_the_setting(self, spec):
        with pytest.raises(ValueError, match=ENV_VAR):
            SnapshotEncryption.from_spec(spec)

    def test_no_keys_is_refused(self):
        with pytest.raises(ValueError, match="at least one key"):
            SnapshotEncryption({})

    def test_missing_cryptography_names_the_extra(self):
        with patch.dict("sys.modules", {"cryptography": None}):
            with pytest.raises(MissingDependencyError, match=r"sagaz\[encryption\]"):
                SnapshotEncryption({"k": NEW_KEY})


# -- the in-memory and filesystem backends ---------------------------------------------


@pytest.fixture(params=["memory", "filesystem", "filesystem-gzip"])
def make_storage(request, tmp_path):
    """A factory of storages sharing one place: what one writes, the next one reads."""

    def make(encryption: SnapshotEncryption | None = None) -> Any:
        if request.param == "memory":
            if not hasattr(make, "memory"):
                make.memory = InMemorySnapshotStorage(encryption=encryption)
            store = make.memory
            store.encryption = encryption
            return store
        return FilesystemSnapshotStorage(
            base_path=str(tmp_path),
            enable_compression=request.param == "filesystem-gzip",
            encryption=encryption,
        )

    make.kind = request.param
    return make


def stored_text(storage: Any) -> str:
    """Everything the storage keeps, as text."""
    if isinstance(storage, InMemorySnapshotStorage):
        return repr(storage._snapshots) + repr(storage._replay_logs)
    import gzip

    parts = []
    for path in storage.base_path.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            gzipped = data[:2] == b"\x1f\x8b"
            parts.append((gzip.decompress(data) if gzipped else data).decode())
    return "\n".join(parts)


class TestRoundTrip:
    async def test_the_context_is_encrypted_and_reads_back(self, make_storage):
        storage = make_storage(keys(("k1", NEW_KEY)))
        saved = snapshot()
        await storage.save_snapshot(saved)

        assert SECRET not in stored_text(storage)
        assert "__sagaz_encrypted__" in stored_text(storage)
        loaded = await storage.get_snapshot(saved.snapshot_id)
        assert loaded.context == {"card": SECRET, "amount": 42}
        assert (await storage.get_latest_snapshot(saved.saga_id)).context == loaded.context
        assert (await storage.list_snapshots(saved.saga_id))[0].context == loaded.context
        at = await storage.get_snapshot_at_time(saved.saga_id, datetime.now(UTC))
        assert at.context == loaded.context

    async def test_the_saved_snapshot_object_is_not_changed(self, make_storage):
        storage = make_storage(keys(("k1", NEW_KEY)))
        saved = snapshot()
        await storage.save_snapshot(saved)
        assert saved.context["card"] == SECRET

    async def test_a_replay_override_is_encrypted_and_reads_back(self, make_storage):
        storage = make_storage(keys(("k1", NEW_KEY)))
        result = replay(uuid4())
        await storage.save_replay_log(result)

        assert SECRET not in stored_text(storage)
        log = await storage.get_replay_log(result.replay_id)
        assert log["context_override"] == {"card": SECRET}
        listed = await storage.list_replays(result.original_saga_id)
        assert listed[0]["context_override"] == {"card": SECRET}

    async def test_without_keys_nothing_is_encrypted(self, make_storage):
        storage = make_storage()
        saved = snapshot()
        await storage.save_snapshot(saved)
        assert SECRET in stored_text(storage)
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET

    async def test_a_plaintext_snapshot_written_before_still_reads(self, make_storage):
        saved = snapshot()
        await make_storage().save_snapshot(saved)
        storage = make_storage(keys(("k1", NEW_KEY)))
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET

    async def test_rotation_decrypts_with_any_key_and_encrypts_with_the_first(self, make_storage):
        older = snapshot()
        await make_storage(keys(("old", OLD_KEY))).save_snapshot(older)

        storage = make_storage(keys(("new", NEW_KEY), ("old", OLD_KEY)))
        assert (await storage.get_snapshot(older.snapshot_id)).context["card"] == SECRET
        newer = snapshot()
        await storage.save_snapshot(newer)

        only_new = make_storage(keys(("new", NEW_KEY)))
        assert (await only_new.get_snapshot(newer.snapshot_id)).context["card"] == SECRET
        with pytest.raises(SnapshotDecryptionError, match="'old', which is not configured"):
            await only_new.get_snapshot(older.snapshot_id)

    async def test_reading_without_a_key_says_so(self, make_storage):
        saved = snapshot()
        await make_storage(keys(("k1", NEW_KEY))).save_snapshot(saved)
        storage = make_storage()
        with pytest.raises(SnapshotKeyMissingError, match=ENV_VAR):
            await storage.get_snapshot(saved.snapshot_id)
        with pytest.raises(SnapshotKeyMissingError, match="no encryption keys"):
            await storage.list_snapshots(saved.saga_id)

    async def test_a_wrong_key_fails_authentication(self, make_storage):
        saved = snapshot()
        await make_storage(keys(("k1", NEW_KEY))).save_snapshot(saved)
        storage = make_storage(keys(("k1", OLD_KEY)))
        with pytest.raises(SnapshotDecryptionError, match="authentication failed"):
            await storage.get_snapshot(saved.snapshot_id)

    async def test_keys_come_from_the_environment(self, make_storage, monkeypatch):
        monkeypatch.setenv(ENV_VAR, f"env:{b64(NEW_KEY)}")
        # A new in-memory storage: the shared one has its keys set already.
        memory = make_storage.kind == "memory"
        storage = InMemorySnapshotStorage() if memory else make_storage()
        saved = snapshot()
        await storage.save_snapshot(saved)
        assert SECRET not in stored_text(storage)
        monkeypatch.delenv(ENV_VAR)
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET


class TestTampering:
    async def test_an_altered_ciphertext_is_refused(self):
        storage = InMemorySnapshotStorage(encryption=keys(("k1", NEW_KEY)))
        saved = snapshot()
        await storage.save_snapshot(saved)
        envelope = storage._snapshots[saved.snapshot_id].context["__sagaz_encrypted__"]
        ct = bytearray(base64.b64decode(envelope["ct"]))
        ct[0] ^= 1
        envelope["ct"] = base64.b64encode(bytes(ct)).decode()
        with pytest.raises(SnapshotDecryptionError, match="authentication failed"):
            await storage.get_snapshot(saved.snapshot_id)

    async def test_a_ciphertext_moved_to_another_snapshot_is_refused(self):
        storage = InMemorySnapshotStorage(encryption=keys(("k1", NEW_KEY)))
        first, second = snapshot(), snapshot()
        await storage.save_snapshot(first)
        await storage.save_snapshot(second)
        storage._snapshots[second.snapshot_id].context = storage._snapshots[
            first.snapshot_id
        ].context
        with pytest.raises(SnapshotDecryptionError):
            await storage.get_snapshot(second.snapshot_id)

    async def test_an_unsupported_envelope_is_refused(self):
        storage = InMemorySnapshotStorage(encryption=keys(("k1", NEW_KEY)))
        saved = snapshot()
        await storage.save_snapshot(saved)
        storage._snapshots[saved.snapshot_id].context["__sagaz_encrypted__"]["v"] = 99
        with pytest.raises(SnapshotDecryptionError, match="unsupported"):
            await storage.get_snapshot(saved.snapshot_id)


# -- Redis, S3 and PostgreSQL, through fakes of their clients -------------------------


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.sets: dict[str, dict[str, float]] = {}

    async def set(self, key, value):
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    async def expire(self, key, ttl):
        return True

    async def delete(self, key):
        return 1 if self.values.pop(key, None) is not None else 0

    async def zadd(self, key, mapping):
        self.sets.setdefault(key, {}).update(mapping)

    async def zrem(self, key, member):
        self.sets.get(key, {}).pop(member, None)

    def _desc(self, key):
        return sorted(self.sets.get(key, {}).items(), key=lambda kv: kv[1], reverse=True)

    async def zrevrange(self, key, start, end):
        members = [m.encode() for m, _ in self._desc(key)]
        return members[start:] if end == -1 else members[start : end + 1]

    async def zrevrangebyscore(self, key, high, low, start=0, num=None):
        members = [m.encode() for m, score in self._desc(key) if score <= high]
        return members[start : start + num] if num else members[start:]


class FakeS3:
    class _MissingKeyError(Exception):
        pass

    # The boto3 client's ``exceptions.NoSuchKey``.
    exceptions = type("exceptions", (), {"NoSuchKey": _MissingKeyError})

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_object(self, Bucket, Key, Body, **_):  # noqa: N803 - boto3 names
        self.objects[Key] = Body

    async def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey(Key)
        body = self.objects[Key]

        class _Body:
            async def read(self):
                return body

        return {"Body": _Body()}

    async def delete_object(self, Bucket, Key):  # noqa: N803
        self.objects.pop(Key, None)


class FakePool:
    """Keeps saga_snapshots rows; answers the INSERT and SELECT ... WHERE snapshot_id."""

    COLUMNS = (
        "snapshot_id",
        "saga_id",
        "saga_name",
        "step_name",
        "step_index",
        "status",
        "context",
        "completed_steps",
        "created_at",
        "retention_until",
        "configuration",
    )

    def __init__(self) -> None:
        self.rows: dict[Any, dict[str, Any]] = {}

    def acquire(self):
        pool = self

        class _Acquire:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc):
                return None

        return _Acquire()

    async def execute(self, sql, *args):
        assert "INSERT INTO saga_snapshots" in sql
        self.rows[args[0]] = dict(zip(self.COLUMNS, args, strict=True))

    async def fetchrow(self, sql, *args):
        return self.rows.get(args[0])


def redis_storage(client: FakeRedis, encryption, compression: bool) -> Any:
    from sagaz.core.storage.backends.redis.snapshot import RedisSnapshotStorage

    storage = RedisSnapshotStorage(enable_compression=compression, encryption=encryption)
    storage._redis = client
    return storage


def s3_storage(client: FakeS3, encryption, compression: bool) -> Any:
    from sagaz.core.storage.backends.s3.snapshot import S3SnapshotStorage

    storage = S3SnapshotStorage(
        bucket_name="snapshots", enable_compression=compression, encryption=encryption
    )
    storage._s3_client = client
    return storage


class TestNetworkBackends:
    @pytest.mark.parametrize("compression", [True, False])
    async def test_redis_round_trip_compressed_then_encrypted(self, compression):
        pytest.importorskip("redis")
        client = FakeRedis()
        storage = redis_storage(client, keys(("k1", NEW_KEY)), compression)
        saved = snapshot()
        await storage.save_snapshot(saved)
        await storage.save_replay_log(replay(saved.saga_id))

        raw = b"".join(client.values.values())
        assert SECRET.encode() not in raw
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET
        assert (await storage.get_latest_snapshot(saved.saga_id)).context["card"] == SECRET
        logs = await storage.list_replays(saved.saga_id)
        assert logs[0]["context_override"] == {"card": SECRET}

        no_key = redis_storage(client, None, compression)
        with pytest.raises(SnapshotKeyMissingError):
            await no_key.get_snapshot(saved.snapshot_id)
        # Deleting reads the saga id only, which is not encrypted: no key needed.
        assert await no_key.delete_snapshot(saved.snapshot_id) is True

    @pytest.mark.parametrize("compression", [True, False])
    async def test_s3_round_trip_compressed_then_encrypted(self, compression):
        pytest.importorskip("aioboto3")
        client = FakeS3()
        storage = s3_storage(client, keys(("k1", NEW_KEY)), compression)
        saved = snapshot()
        await storage.save_snapshot(saved)

        assert all(SECRET.encode() not in body for body in client.objects.values())
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET
        assert (await storage.list_snapshots(saved.saga_id))[0].context["card"] == SECRET

        older = s3_storage(client, None, compression)
        plain = snapshot()
        await older.save_snapshot(plain)
        assert (await storage.get_snapshot(plain.snapshot_id)).context["card"] == SECRET

    async def test_postgresql_stores_the_envelope_in_the_context_column(self):
        pytest.importorskip("asyncpg")
        from sagaz.core.storage.backends.postgresql.snapshot import PostgreSQLSnapshotStorage

        pool = FakePool()
        storage = PostgreSQLSnapshotStorage("postgresql://unused", encryption=keys(("k", NEW_KEY)))
        storage._pool = pool
        saved = snapshot()
        await storage.save_snapshot(saved)

        column = json.loads(pool.rows[saved.snapshot_id]["context"])
        assert set(column) == {"__sagaz_encrypted__"}
        assert SECRET not in json.dumps(column)
        assert (await storage.get_snapshot(saved.snapshot_id)).context["card"] == SECRET


async def test_snapshots_older_than_a_time_are_found_through_the_index(tmp_path):
    """get_snapshot_at_time reads through get_snapshot; it decrypts once, at the end."""
    storage = FilesystemSnapshotStorage(str(tmp_path), encryption=keys(("k1", NEW_KEY)))
    saga_id = uuid4()
    now = datetime.now(UTC)
    await storage.save_snapshot(snapshot(saga_id, "a", now - timedelta(minutes=2)))
    await storage.save_snapshot(snapshot(saga_id, "b", now - timedelta(minutes=1)))
    found = await storage.get_snapshot_at_time(saga_id, now - timedelta(seconds=90))
    assert found.step_name == "a"
    assert found.context["card"] == SECRET


class TestEdges:
    def test_what_is_already_sealed_is_not_sealed_again(self):
        encryption = keys(("k1", NEW_KEY))
        sealed = encryption.seal_snapshot(snapshot())
        assert encryption.seal_snapshot(sealed) is sealed
        sealed_replay = encryption.seal_replay(replay(uuid4()))
        assert encryption.seal_replay(sealed_replay) is sealed_replay

    def test_an_encrypted_replay_log_needs_a_key(self):
        from sagaz.core.storage.snapshot_encryption import open_replay_log

        sealed = keys(("k1", NEW_KEY)).seal_replay(replay(uuid4()))
        log = {"replay_id": str(sealed.replay_id), "context_override": sealed.context_override}
        with pytest.raises(SnapshotKeyMissingError):
            open_replay_log(log, None)

    async def test_a_snapshot_passed_by_keyword_is_sealed_too(self):
        storage = InMemorySnapshotStorage(encryption=keys(("k1", NEW_KEY)))
        taken = snapshot()
        await storage.save_snapshot(snapshot=taken)
        stored = storage._snapshots[taken.snapshot_id]
        assert SECRET not in json.dumps(stored.context)
