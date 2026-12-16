"""The worker ``sagaz deploy`` generates reads its database from DATABASE_URL (#954).

DATABASE_URL is the database holding the outbox table: the separate outbox database
when one is chosen, the saga database otherwise.
"""

from __future__ import annotations

import warnings

import pytest

from tests.unit.consistency._generated import hybrid_env, k8s_benchmark_env, selfhost_env

GENERATORS = {"selfhost": selfhost_env, "hybrid": hybrid_env}


@pytest.mark.parametrize("target", sorted(GENERATORS))
def test_one_database_is_the_outbox_database(target, tmp_path):
    env = GENERATORS[target](tmp_path)
    assert env["DATABASE_URL"].endswith("/sagaz")
    assert "POSTGRES_URL" not in env


@pytest.mark.parametrize("target", sorted(GENERATORS))
def test_a_separate_outbox_database_is_the_one_the_worker_reads(target, tmp_path):
    env = GENERATORS[target](tmp_path, outbox_storage="postgresql")
    assert env["DATABASE_URL"].endswith("/sagaz_outbox")
    assert "POSTGRES_URL" not in env


def test_the_k8s_benchmark_job_sets_database_url(tmp_path):
    envs = k8s_benchmark_env(tmp_path)
    benchmark = envs["job.yaml:benchmark"]
    assert "DATABASE_URL" in benchmark
    assert all("POSTGRES_URL" not in env for env in envs.values())


@pytest.mark.parametrize("outbox_storage", ["same", "postgresql"])
@pytest.mark.parametrize("target", sorted(GENERATORS))
def test_the_worker_starts_on_the_generated_environment(
    target, outbox_storage, tmp_path, monkeypatch
):
    """The worker's loaders read the generated env without exiting or warning."""
    from sagaz.core.outbox import _worker_bootstrap as bootstrap
    from sagaz.core.outbox._worker_settings import WorkerProcessSettings
    from sagaz.core.outbox.types import OutboxConfig

    env = GENERATORS[target](tmp_path, outbox_storage=outbox_storage)
    for name in ("DATABASE_URL", "POSTGRES_URL", "BROKER_URL", "SAGAZ_OUTBOX_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        WorkerProcessSettings.from_env()
        storage = bootstrap.get_storage()
        bootstrap.get_broker()
        OutboxConfig.from_env()
        bootstrap.get_cdc_source()
    assert storage.connection_string == env["DATABASE_URL"]


class TestPostgresUrlAlias:
    """POSTGRES_URL, which earlier ``sagaz deploy`` releases wrote, still works."""

    def test_it_is_read_with_a_deprecation_warning(self, monkeypatch):
        from sagaz.core.outbox._worker_bootstrap import get_storage

        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("POSTGRES_URL", "postgresql://old@db/sagaz")
        with pytest.warns(DeprecationWarning, match="POSTGRES_URL"):
            storage = get_storage()
        assert storage.connection_string == "postgresql://old@db/sagaz"

    def test_database_url_wins_when_both_are_set(self, monkeypatch, recwarn):
        from sagaz.core.outbox._worker_bootstrap import get_storage

        monkeypatch.setenv("DATABASE_URL", "postgresql://new@db/sagaz")
        monkeypatch.setenv("POSTGRES_URL", "postgresql://old@db/sagaz")
        assert get_storage().connection_string == "postgresql://new@db/sagaz"
        assert not [w for w in recwarn if issubclass(w.category, DeprecationWarning)]

    def test_pg_logical_cdc_falls_back_to_it(self, monkeypatch):
        from sagaz.core.outbox._worker_bootstrap import get_cdc_source

        for name in ("DATABASE_URL", "SAGAZ_CDC_DSN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("SAGAZ_OUTBOX_MODE", "cdc")
        monkeypatch.setenv("POSTGRES_URL", "postgresql://old@db/sagaz")
        with pytest.warns(DeprecationWarning, match="POSTGRES_URL"):
            source = get_cdc_source()
        assert source is not None
