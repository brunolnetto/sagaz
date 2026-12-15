"""A forward resume survives real process restarts on PostgreSQL (#718).

Re-runs the scenarios of ``test_forward_resume_processes`` (each phase its own process,
killed at a chosen point) against PostgreSQL: the classic saga storage and the unified
log, in a database of their own. Each saga has its own id and idempotency key, so the
scenarios share the database without cleaning it.
"""

from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

import pytest

from tests.unit.core.test_forward_resume_processes import (
    Saga,
    TestConcurrentOperators,
    TestCrashAfterTheDecision,
    TestCrashDuringAStep,
    TestIdempotencyKeysAcrossARestart,
)

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

__all__ = [
    "TestConcurrentOperators",
    "TestCrashAfterTheDecision",
    "TestCrashDuringAStep",
    "TestIdempotencyKeysAcrossARestart",
]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_frr_{uuid4().hex[:8]}"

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


@pytest.fixture(params=["classic", "unified"])
def stores(request, database_url, tmp_path) -> Callable[..., Saga]:
    def saga(*, keyed: bool = False) -> Saga:
        journal = tmp_path / f"{uuid4().hex}.journal"
        return Saga(request.param, database_url, journal, keyed=keyed)

    return saga
