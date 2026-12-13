"""``sagaz.yaml`` applies its ``outbox_storage:`` section (#807)."""

from __future__ import annotations

import textwrap

import pytest

from sagaz.core.config import SagaConfig


def kind(storage: object) -> str:
    """The class name: another test may reload the storage modules, so not isinstance."""
    return type(storage).__name__


def load(tmp_path, text: str) -> SagaConfig:
    path = tmp_path / "sagaz.yaml"
    path.write_text(textwrap.dedent(text))
    return SagaConfig.from_file(path, substitute_env=False)


def test_postgresql_by_url(tmp_path):
    config = load(
        tmp_path,
        """
        outbox_storage:
          type: postgresql
          connection:
            url: postgresql://app@db:5432/outbox
        """,
    )
    assert kind(config.outbox_storage) == "PostgreSQLOutboxStorage"
    assert config.outbox_storage.connection_string == "postgresql://app@db:5432/outbox"


def test_postgresql_by_components(tmp_path):
    config = load(
        tmp_path,
        """
        outbox_storage:
          connection: {host: db, port: 6543, user: app, password: s, database: outbox}
        """,
    )
    assert kind(config.outbox_storage) == "PostgreSQLOutboxStorage"  # the default type
    assert config.outbox_storage.connection_string == "postgresql://app:s@db:6543/outbox"


def test_redis(tmp_path):
    config = load(
        tmp_path,
        """
        outbox_storage:
          type: redis
          connection: {url: "redis://cache:6379/2"}
        """,
    )
    assert kind(config.outbox_storage) == "RedisOutboxStorage"
    assert config.outbox_storage._redis_url == "redis://cache:6379/2"


def test_sqlite(tmp_path):
    db = tmp_path / "outbox.db"
    config = load(
        tmp_path,
        f"""
        outbox_storage:
          type: sqlite
          connection: {{url: "sqlite:///{db}"}}
        """,
    )
    assert kind(config.outbox_storage) == "SQLiteOutboxStorage"
    assert config.outbox_storage.db_path == str(db)


def test_memory(tmp_path):
    config = load(tmp_path, "outbox_storage: {type: memory}\n")
    assert kind(config.outbox_storage) == "InMemoryOutboxStorage"


def test_without_the_section_the_outbox_is_still_derived(tmp_path):
    config = load(tmp_path, "storage: {type: memory}\n")
    assert config.outbox_storage is None  # derived from the saga storage, as before


@pytest.mark.parametrize(
    ("text", "error", "message"),
    [
        ("outbox_storage: {type: mongo}\n", ValueError, "outbox_storage.type must be one of"),
        ("outbox_storage: {kind: redis}\n", ValueError, "outbox_storage: unknown key 'kind'"),
        (
            "outbox_storage: {connection: {hots: db}}\n",
            ValueError,
            "outbox_storage.connection: unknown key 'hots'",
        ),
        ("outbox_storage: redis\n", TypeError, "outbox_storage must be a mapping"),
        (
            "outbox_storage: {type: sqlite, connection: {url: ./x.db}}\n",
            ValueError,
            "outbox_storage.connection.url must be a sqlite:// URL",
        ),
        (
            "outbox_storage: {type: redis, connection: {url: 5}}\n",
            TypeError,
            "outbox_storage.connection.url must be a string",
        ),
    ],
)
def test_an_invalid_section_is_refused(tmp_path, text, error, message):
    with pytest.raises(error, match=message):
        load(tmp_path, text)
