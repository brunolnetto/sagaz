"""The ``outbox_storage:`` section of ``sagaz.yaml`` (#807).

It takes the shape of ``storage:``: a ``type`` and a ``connection``. Without it, the
outbox storage is derived from the saga storage and uses its database. An event written
atomically with business data needs the outbox on that data's database.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from sagaz.core._checks import one_of
from sagaz.core.config._sources import known_keys, section

if TYPE_CHECKING:
    from sagaz.core.listeners import OutboxSagaListener
    from sagaz.core.outbox.brokers.base import BaseBroker
    from sagaz.core.storage.interfaces.outbox import OutboxStorage

SECTION = "outbox_storage"
_TYPES = ("postgresql", "postgres", "redis", "sqlite", "memory")
_KEYS = ("type", "connection")
_CONNECTION = ("url", "host", "port", "user", "password", "database")


def outbox_storage_from_file(data: Mapping[str, object]) -> OutboxStorage | None:
    """The outbox storage the file's ``outbox_storage:`` section names, or None if absent."""
    config = section(data, SECTION)
    if not config:
        return None
    known_keys(SECTION, config, _KEYS)
    kind = str(config.get("type") or "postgresql").lower()
    one_of(f"{SECTION}.type", kind, _TYPES)
    connection = section(config, "connection")
    known_keys(f"{SECTION}.connection", connection, _CONNECTION)
    url = connection.get("url")
    if url is not None and not isinstance(url, str):
        msg = f"{SECTION}.connection.url must be a string, not {url!r}"
        raise TypeError(msg)
    return _build(kind, url, connection)


def _build(kind: str, url: str | None, connection: Mapping[str, object]) -> OutboxStorage:
    if kind in ("postgresql", "postgres"):
        from sagaz.core.config._storage import StorageConfigManager
        from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

        return PostgreSQLOutboxStorage(
            url or StorageConfigManager._build_postgres_url(dict(connection))
        )
    if kind == "redis":
        from sagaz.core.storage.backends.redis.outbox import RedisOutboxStorage

        return RedisOutboxStorage(url or "redis://localhost:6379")
    if kind == "sqlite":
        from sagaz.core.config._storage import sqlite_path
        from sagaz.core.storage.backends.sqlite.outbox import SQLiteOutboxStorage

        return SQLiteOutboxStorage(sqlite_path(url or "sqlite://:memory:", SECTION))
    from sagaz.core.storage.backends.memory.outbox import InMemoryOutboxStorage

    return InMemoryOutboxStorage()


def outbox_listener(storage: OutboxStorage, broker: BaseBroker) -> OutboxSagaListener:
    """The outbox listener of a config with a broker, with its optimistic publisher.

    ``OUTBOX_OPTIMISTIC`` and ``OUTBOX_OPTIMISTIC_TIMEOUT_MS`` set the publisher (#943).
    """
    from sagaz.core.listeners import OutboxSagaListener
    from sagaz.core.outbox.optimistic_publisher import OptimisticPublisher

    publisher = OptimisticPublisher.from_env(storage, broker)
    return OutboxSagaListener(storage=storage, publisher=publisher)
