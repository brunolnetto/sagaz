"""Forward resume (#716), the operator API (#717, #835, #915) and restarts (#718) on PostgreSQL.

Re-runs the unit scenarios of ``test_forward_resume_engine``, ``test_forward_resume_restart``
and ``test_operator_recovery_api`` against PostgreSQL, the classic saga storage and the
unified log, in a database of its own.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.unit.core.test_forward_resume_engine import (
    Layout,
    TestPendingSteps,
    TestRefused,
    TestRestart,
    TestResume,
    TestSkip,
)
from tests.unit.core.test_forward_resume_restart import (  # noqa: F401 - the fixture
    TestContinueResumed,
    TestCrashBeforeTheFirstStep,
    TestIdempotencyKeysOnEveryLayout,
    with_keys,
)
from tests.unit.core.test_operator_recovery_api import (
    TestOneOperatorWins,
    TestResolve,
    TestResumeForward,
    TestStaleClaim,
    clock,
)

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

__all__ = [
    "TestContinueResumed",
    "TestCrashBeforeTheFirstStep",
    "TestIdempotencyKeysOnEveryLayout",
    "TestOneOperatorWins",
    "TestPendingSteps",
    "TestRefused",
    "TestResolve",
    "TestRestart",
    "TestResume",
    "TestResumeForward",
    "TestSkip",
    "TestStaleClaim",
    "clock",
]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_fr_{uuid4().hex[:8]}"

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


@pytest.fixture(params=["classic-postgresql", "unified-postgresql"])
async def layout(request, database_url):
    if request.param.startswith("classic"):
        async with PostgreSQLSagaStorage(database_url, pool_min_size=1, pool_max_size=3) as storage:
            yield Layout(request.param, storage=storage)
            pool = await storage._get_pool()
            async with pool.acquire() as conn:
                await conn.execute("TRUNCATE sagas, saga_steps")
        return  # the context closes the pool: close() leaves it open
    log = PostgreSQLSagaLogStore(database_url)
    yield Layout(request.param, log=log)
    if log._pool is not None:
        async with log._pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE saga_transaction, saga_activity, saga_log_event, saga_snapshot"
            )
    await log.close()
