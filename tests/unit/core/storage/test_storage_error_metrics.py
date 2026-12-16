"""``sagaz_storage_errors_total``: every storage backend counts its failed calls (#735).

The contract (docs/reference/metrics.md, "Storage errors and pools"): one increment per storage
call that raised to its caller, labelled ``store``, ``backend``, ``operation`` and
``kind``; a miss is not an error.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sqlite3
from uuid import uuid4

import pytest

from sagaz.core.storage import _error_metrics
from sagaz.core.storage._error_metrics import BACKENDS, KINDS, InstrumentedStorage, error_kind
from sagaz.core.storage.base import SagaNotFoundError, SagaStorageConnectionError
from sagaz.core.storage.core import errors
from sagaz.core.storage.interfaces.saga import SagaStorage

pytest.importorskip("prometheus_client")
from prometheus_client import REGISTRY  # noqa: E402

#: Every built-in storage class, its labels, and a call that every backend of its store has.
BACKEND_CLASSES = {
    "sagaz.core.storage.backends.memory.saga.InMemorySagaStorage": ("saga", "memory"),
    "sagaz.core.storage.backends.sqlite.saga.SQLiteSagaStorage": ("saga", "sqlite"),
    "sagaz.core.storage.backends.postgresql.saga.PostgreSQLSagaStorage": ("saga", "postgresql"),
    "sagaz.core.storage.backends.redis.saga.RedisSagaStorage": ("saga", "redis"),
    "sagaz.choreography.state.memory.InMemoryParticipantState": ("saga", "memory"),
    "sagaz.choreography.state.sqlite.SQLiteParticipantState": ("saga", "sqlite"),
    "sagaz.choreography.state.postgresql.PostgreSQLParticipantState": ("saga", "postgresql"),
    "sagaz.core.storage.backends.memory.outbox.InMemoryOutboxStorage": ("outbox", "memory"),
    "sagaz.core.storage.backends.sqlite.outbox.SQLiteOutboxStorage": ("outbox", "sqlite"),
    "sagaz.core.storage.backends.postgresql.outbox.PostgreSQLOutboxStorage": (
        "outbox",
        "postgresql",
    ),
    "sagaz.core.storage.backends.redis.outbox.RedisOutboxStorage": ("outbox", "redis"),
    "sagaz.core.storage.saga_log._sqlite_outbox.SharedSQLiteOutboxStorage": ("outbox", "sqlite"),
    "sagaz.core.storage.backends.memory_snapshot.InMemorySnapshotStorage": ("snapshot", "memory"),
    "sagaz.core.storage.backends.postgresql.snapshot.PostgreSQLSnapshotStorage": (
        "snapshot",
        "postgresql",
    ),
    "sagaz.core.storage.backends.redis.snapshot.RedisSnapshotStorage": ("snapshot", "redis"),
    "sagaz.core.storage.backends.s3.snapshot.S3SnapshotStorage": ("snapshot", "s3"),
    "sagaz.core.storage.backends.filesystem_snapshot.FilesystemSnapshotStorage": (
        "snapshot",
        "filesystem",
    ),
    "sagaz.core.storage.event_store.memory.InMemoryEventStore": ("event_store", "memory"),
    "sagaz.core.storage.event_store.sqlite.SQLiteEventStore": ("event_store", "sqlite"),
    "sagaz.core.storage.event_store.postgresql.PostgreSQLEventStore": (
        "event_store",
        "postgresql",
    ),
    "sagaz.core.storage.saga_log.memory.InMemorySagaLogStore": ("saga_log", "memory"),
    "sagaz.core.storage.saga_log.sqlite.SQLiteSagaLogStore": ("saga_log", "sqlite"),
    "sagaz.core.storage.saga_log.postgresql.PostgreSQLSagaLogStore": ("saga_log", "postgresql"),
}
#: Wrappers that delegate to another store, which counts the failure.
DELEGATING = [
    "sagaz.core.storage.saga_log.event_store.SagaLogEventStore",
    "sagaz.choreography.state.unified.UnifiedParticipantState",
    "sagaz.core.tenant.encryption._storage.EncryptedSagaStorage",
]
#: One call per store, as ``(operation, args)``.
CALLS = {
    "saga": ("load_saga_state", ("missing",)),
    "outbox": ("get_by_id", ("missing",)),
    "snapshot": ("list_snapshots", (uuid4(),)),
    "event_store": ("load_stream", ("missing",)),
    "saga_log": ("get_transaction", ("missing",)),
}
PARTICIPANT_CALL = ("was_compensated", ("participant", "missing"))


def load(path: str) -> type:
    module, name = path.rsplit(".", 1)
    try:
        return getattr(importlib.import_module(module), name)
    except ImportError as exc:  # an optional dependency (boto3, redis) is missing
        pytest.skip(f"{path}: {exc}")


def errors_total(store: str, backend: str, operation: str, kind: str) -> float:
    labels = {"store": store, "backend": backend, "operation": operation, "kind": kind}
    return REGISTRY.get_sample_value("sagaz_storage_errors_total", labels) or 0.0


def all_errors() -> float:
    return sum(
        sample.value
        for family in REGISTRY.collect()
        if family.name == "sagaz_storage_errors"
        for sample in family.samples
        if sample.name == "sagaz_storage_errors_total"
    )


def call_for(cls: type, store: str) -> tuple[str, tuple[object, ...]]:
    if hasattr(cls, PARTICIPANT_CALL[0]):
        return PARTICIPANT_CALL
    return CALLS[store]


@pytest.mark.parametrize("path", sorted(BACKEND_CLASSES), ids=lambda p: p.rsplit(".", 1)[1])
def test_every_backend_resolves_its_labels(path):
    cls = load(path)
    store, backend = BACKEND_CLASSES[path]
    assert cls._storage_metrics_store == store
    assert _error_metrics.backend_of(cls) == backend


@pytest.mark.parametrize("path", sorted(BACKEND_CLASSES), ids=lambda p: p.rsplit(".", 1)[1])
def test_every_public_async_method_is_counted(path):
    """Every operation is wrapped, inherited ones and those a later method adds."""
    cls = load(path)
    for name, member in inspect.getmembers(cls, inspect.iscoroutinefunction):
        if not name.startswith("_"):
            assert getattr(member, _error_metrics._MARK, False), f"{cls.__name__}.{name}"


@pytest.mark.parametrize("path", sorted(BACKEND_CLASSES), ids=lambda p: p.rsplit(".", 1)[1])
async def test_every_backend_counts_a_failed_call_once(path):
    """The parity test: the same failure (a store with no connection or state) counts
    one error, with the same labels, in every backend."""
    cls = load(path)
    store, backend = BACKEND_CLASSES[path]
    operation, args = call_for(cls, store)
    broken = object.__new__(cls)  # never initialised: every access to its state fails
    before = errors_total(store, backend, operation, "other")
    total = all_errors()

    with pytest.raises(AttributeError):
        await getattr(broken, operation)(*args)

    assert errors_total(store, backend, operation, "other") == before + 1
    assert all_errors() == total + 1


@pytest.mark.parametrize("path", DELEGATING, ids=lambda p: p.rsplit(".", 1)[1])
def test_a_store_that_delegates_is_not_counted_itself(path):
    cls = load(path)
    assert _error_metrics.backend_of(cls) is None
    assert not any(
        getattr(member, _error_metrics._MARK, False)
        for _, member in inspect.getmembers(cls, inspect.iscoroutinefunction)
    )


async def test_a_miss_is_not_an_error():
    from sagaz.core.storage.backends.memory.outbox import InMemoryOutboxStorage
    from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage

    total = all_errors()
    assert await InMemorySagaStorage().load_saga_state("missing") is None
    with pytest.raises(KeyError):
        await InMemoryOutboxStorage().requeue_dead_letter_event("missing")
    assert all_errors() == total


async def test_a_real_sqlite_failure_is_counted(tmp_path):
    from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
    from sagaz.core.types import SagaStatus

    storage = SQLiteSagaStorage(str(tmp_path / "missing" / "dir" / "saga.db"))
    total = all_errors()
    with pytest.raises(Exception):  # noqa: B017 - whatever the driver raises
        await storage.save_saga_state("s1", "order", SagaStatus.EXECUTING, [], {})
    assert all_errors() == total + 1


class FlakyStore(SagaStorage):
    """A memory-backed test store whose calls call one another."""

    _storage_metrics_backend = "memory"

    async def save_saga_state(self, *args: object, **kwargs: object) -> None:
        raise errors.ConnectionError

    async def load_saga_state(self, saga_id: str) -> dict[str, object] | None:
        await self.save_saga_state()  # its error goes through: one failed call
        return None

    async def delete_saga_state(self, saga_id: str) -> bool:
        try:
            await self.save_saga_state()
        except errors.ConnectionError:
            return False  # handled inside the call: not an error
        return True

    async def list_sagas(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
        raise SagaNotFoundError

    async def update_step_state(self, *args: object, **kwargs: object) -> None:
        await asyncio.sleep(0)
        raise TimeoutError

    async def get_saga_statistics(self) -> dict[str, object]:
        raise NotImplementedError

    async def cleanup_completed_sagas(self, *args: object, **kwargs: object) -> int:
        return 0

    async def health_check(self) -> dict[str, object]:
        return {}


async def test_a_call_that_calls_another_counts_once():
    store = FlakyStore()
    before = errors_total("saga", "memory", "load_saga_state", "connection")
    inner = errors_total("saga", "memory", "save_saga_state", "connection")
    with pytest.raises(errors.ConnectionError):
        await store.load_saga_state("s1")
    assert errors_total("saga", "memory", "load_saga_state", "connection") == before + 1
    assert errors_total("saga", "memory", "save_saga_state", "connection") == inner


async def test_an_error_handled_inside_a_call_is_not_counted():
    total = all_errors()
    assert await FlakyStore().delete_saga_state("s1") is False
    assert all_errors() == total


async def test_misses_and_unsupported_operations_are_not_counted():
    store = FlakyStore()
    total = all_errors()
    with pytest.raises(SagaNotFoundError):
        await store.list_sagas()
    with pytest.raises(NotImplementedError):
        await store.get_saga_statistics()
    assert all_errors() == total


async def test_the_kind_label_says_what_failed():
    before = errors_total("saga", "memory", "update_step_state", "timeout")
    with pytest.raises(TimeoutError):
        await FlakyStore().update_step_state()
    assert errors_total("saga", "memory", "update_step_state", "timeout") == before + 1


def test_instrumenting_keeps_abstract_methods_abstract():
    class Partial(SagaStorage):
        _storage_metrics_backend = "memory"

    assert Partial.__abstractmethods__ == SagaStorage.__abstractmethods__


def test_an_unknown_backend_label_is_not_used():
    class Custom(FlakyStore):
        _storage_metrics_backend = "cassandra"

    assert _error_metrics.backend_of(Custom) is None  # the module name says nothing


def _third_party(name: str, base: type[Exception] = Exception) -> Exception:
    """An exception named like a class of asyncpg, redis or botocore."""
    return type(name, (base,), {})()


_ROLLBACK = type("TransactionRollbackError", (Exception,), {})


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (errors.ConnectionError("x"), "connection"),
        (SagaStorageConnectionError("x"), "connection"),
        (ConnectionRefusedError(), "connection"),
        (_third_party("ConnectionDoesNotExistError"), "connection"),
        (TimeoutError(), "timeout"),
        (_third_party("QueryCanceledError"), "timeout"),
        (errors.SerializationError(), "serialization"),
        (json.JSONDecodeError("x", "doc", 0), "serialization"),
        (errors.TransactionError(), "transaction"),
        (_third_party("SerializationError", _ROLLBACK), "transaction"),  # asyncpg's
        (errors.ConcurrencyError(), "concurrency"),
        (_third_party("WatchError"), "concurrency"),
        (errors.CapacityError(), "capacity"),
        (_third_party("TooManyConnectionsError"), "capacity"),
        (sqlite3.OperationalError("disk I/O error"), "other"),
        (ValueError("bad"), "other"),
    ],
)  # fmt: skip
def test_error_kinds(exc, kind):
    assert kind in (*KINDS, "other")
    assert error_kind(exc) == kind


@pytest.mark.parametrize(
    "exc",
    [
        errors.NotFoundError(),
        SagaNotFoundError("x"),
        KeyError("x"),
        FileNotFoundError("x"),
        NotImplementedError(),
    ],
)
def test_misses_have_no_kind(exc):
    assert error_kind(exc) is None


def test_the_label_values_are_the_contract():
    assert BACKENDS == ("postgresql", "sqlite", "redis", "memory", "s3", "filesystem")
    assert (*KINDS, "other") == (
        "connection",
        "timeout",
        "serialization",
        "transaction",
        "concurrency",
        "capacity",
        "other",
    )
    stores = {store for store, _ in BACKEND_CLASSES.values()}
    assert stores == {"saga", "outbox", "snapshot", "event_store", "saga_log"}
