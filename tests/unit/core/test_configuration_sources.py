"""Environment variables, sagaz.yaml and storage arguments are read strictly (#660, #730)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from sagaz import SagaConfig
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage

_SAGAZ = {name: value for name, value in os.environ.items() if name.startswith("SAGAZ_")}


def from_env(**variables: str) -> SagaConfig:
    with patch.dict(os.environ, variables):
        for name in _SAGAZ:
            if name not in variables:
                os.environ.pop(name, None)
        return SagaConfig.from_env(load_dotenv=False)


def from_file(tmp_path: Path, text: str) -> SagaConfig:
    path = tmp_path / "sagaz.yaml"
    path.write_text(text, encoding="utf-8")
    return SagaConfig.from_file(path)


class TestEnvironment:
    @pytest.mark.parametrize(
        ("variables", "message"),
        [
            ({"SAGAZ_METRICS": "maybe"}, "SAGAZ_METRICS must be true or false, not 'maybe'"),
            ({"SAGAZ_METRICS_ENABLED": "maybe"}, "SAGAZ_METRICS_ENABLED must be true or false"),
            ({"SAGAZ_TRACING_ENABLED": "2"}, "SAGAZ_TRACING_ENABLED must be true or false"),
            ({"SAGAZ_DEFAULT_TIMEOUT": "abc"}, "SAGAZ_DEFAULT_TIMEOUT must be a number, not 'abc'"),
            ({"SAGAZ_DEFAULT_MAX_RETRIES": "1.5"}, "SAGAZ_DEFAULT_MAX_RETRIES must be an integer"),
            ({"SAGAZ_DEFAULT_TIMEOUT": "-5"}, "SagaConfig.default_timeout must be a number > 0"),
            ({"SAGAZ_FAILURE_STRATEGY": "SOMETIMES"}, "failure_strategy must be one of"),
            ({"SAGAZ_STORAGE_TYPE": "postgress"}, "SAGAZ_STORAGE_TYPE must be one of"),
            ({"SAGAZ_BROKER_TYPE": "nats"}, "SAGAZ_BROKER_TYPE must be one of"),
        ],
    )
    def test_a_value_that_cannot_be_read_is_refused(self, variables, message):
        with pytest.raises(ValueError, match=message):
            from_env(**variables)

    def test_valid_values_are_applied(self):
        config = from_env(
            SAGAZ_METRICS_ENABLED="false",
            SAGAZ_TRACING="yes",
            SAGAZ_LOGGING="0",
            SAGAZ_DEFAULT_TIMEOUT="12.5",
            SAGAZ_DEFAULT_MAX_RETRIES="0",
            SAGAZ_FAILURE_STRATEGY="WAIT_ALL",
            SAGAZ_STORAGE_TYPE="memory",
            SAGAZ_BROKER_TYPE="memory",
        )
        assert (config.metrics, config.tracing, config.logging) == (False, True, False)
        assert (config.default_timeout, config.default_max_retries) == (12.5, 0)
        assert config.failure_strategy == "WAIT_ALL"
        assert config.broker is None

    def test_the_short_name_wins_and_empty_values_are_unset(self):
        config = from_env(SAGAZ_METRICS="true", SAGAZ_METRICS_ENABLED="false", SAGAZ_TRACING="")
        assert config.metrics is True
        assert config.tracing is False


class TestFile:
    def test_a_misspelled_key_is_refused_with_a_hint(self, tmp_path):
        with pytest.raises(ValueError, match="unknown key 'default_timout'.*execution.default"):
            from_file(tmp_path, "default_timout: 5\n")
        with pytest.raises(ValueError, match="unknown key 'brokr'; did you mean 'broker'"):
            from_file(tmp_path, "brokr: {}\n")

    @pytest.mark.parametrize(
        ("text", "error", "message"),
        [
            ("execution:\n  default_timout: 5\n", ValueError, "execution: unknown key"),
            ("observability:\n  promethus: {}\n", ValueError, "did you mean 'prometheus'"),
            ("observability:\n  tracing:\n    enabled: maybe\n", ValueError, "true or false"),
            ("execution:\n  default_timeout: soon\n", ValueError, "must be a number"),
            ("execution: 5\n", TypeError, "execution must be a mapping"),
            ("- a list\n", TypeError, "expected a mapping"),
            ("storage:\n  type: mongo\n", ValueError, "storage.type must be one of"),
            ("broker:\n  type: nats\n", ValueError, "broker.type must be one of"),
        ],
    )
    def test_an_invalid_file_is_refused(self, tmp_path, text, error, message):
        with pytest.raises(error, match=message):
            from_file(tmp_path, text)

    def test_the_settings_are_applied(self, tmp_path):
        config = from_file(
            tmp_path,
            "version: '1.0'\n"
            "project: {name: shop}\n"
            "storage: {type: memory}\n"
            "observability:\n"
            "  prometheus: {enabled: 'false'}\n"
            "  tracing: {enabled: true}\n"
            "execution:\n"
            "  default_timeout: '30'\n"
            "  default_max_retries: 0\n"
            "  failure_strategy: WAIT_ALL\n",
        )
        assert (config.metrics, config.tracing, config.logging) == (False, True, True)
        assert (config.default_timeout, config.default_max_retries) == (30.0, 0)
        assert config.failure_strategy == "WAIT_ALL"

    def test_the_project_file_of_sagaz_init_is_read(self, tmp_path):
        config = from_file(
            tmp_path,
            "name: shop\nversion: '0.1.0'\nprofile: default\npaths: [sagas/]\n"
            "config: {default_timeout: 60, failure_strategy: FAIL_FAST_WITH_GRACE}\n"
            "observability:\n  metrics: {enabled: false}\n  logging: {level: INFO}\n",
        )
        assert config.metrics is False
        assert config.default_timeout == 60

    def test_a_sqlite_storage_is_built(self, tmp_path):
        pytest.importorskip("aiosqlite")
        config = from_file(
            tmp_path, "storage:\n  type: sqlite\n  connection:\n    url: sqlite:///./x.db\n"
        )
        assert config.storage.db_path == "./x.db"


class TestStorages:
    def test_list_sagas_refuses_a_negative_page(self):
        storage = InMemorySagaStorage()
        with pytest.raises(ValueError, match="list_sagas limit must be an integer >= 0, not -1"):
            asyncio.run(storage.list_sagas(limit=-1))
        with pytest.raises(ValueError, match="list_sagas offset must be an integer >= 0"):
            asyncio.run(storage.list_sagas(offset=-1))
        assert asyncio.run(storage.list_sagas(limit=0)) == []

    def test_redis_settings_are_checked(self):
        pytest.importorskip("redis")
        from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

        with pytest.raises(ValueError, match="default_ttl must be an integer > 0, not -1"):
            RedisSagaStorage("redis://localhost:1", default_ttl=-1)
        with pytest.raises(ValueError, match="redis_url must start with one of"):
            RedisSagaStorage("http://localhost:6379")
        RedisSagaStorage("rediss://localhost:1", default_ttl=1)
        RedisSagaStorage("unix:///tmp/redis.sock", default_ttl=None)

    def test_postgresql_settings_are_checked(self):
        pytest.importorskip("asyncpg")
        from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

        url = "postgresql://x@localhost:1/y"
        with pytest.raises(ValueError, match="pool_max_size must be an integer > 0, not -1"):
            PostgreSQLSagaStorage(url, pool_max_size=-1)
        with pytest.raises(ValueError, match=r"pool_min_size \(10\) must not exceed"):
            PostgreSQLSagaStorage(url, pool_min_size=10, pool_max_size=1)
        with pytest.raises(ValueError, match="connection_string must start with one of"):
            PostgreSQLSagaStorage("mysql://x@localhost/y")
        PostgreSQLSagaStorage("postgres://x@localhost:1/y", pool_min_size=0, pool_max_size=1)

    def test_sqlite_needs_a_path(self):
        pytest.importorskip("aiosqlite")
        from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

        with pytest.raises(ValueError, match="db_path must be a non-empty string"):
            SQLiteSagaStorage("")
        SQLiteSagaStorage(":memory:")
        SQLiteSagaStorage(Path("sagas.db"))
