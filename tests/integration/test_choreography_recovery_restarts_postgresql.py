"""A stopped choreography across restarts and replicas, on PostgreSQL (#909).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration.test_choreography_recovery_postgresql import (
    database_url,  # noqa: F401 - the fixture
)
from tests.integration.test_choreography_stops_postgresql import make_state
from tests.unit._choreography_restarts import Database, ReplicaScenarios, RestartScenarios

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(params=["state", "unified"])
def database(request, database_url) -> Database:  # noqa: F811
    async def state() -> Any:
        made, close = make_state("state", database_url)
        return {"state": made}, close

    async def unified() -> Any:
        made, close = make_state("unified", database_url)
        return {"saga_log": made.log}, close  # type: ignore[attr-defined]

    if request.param == "state":
        return Database(state, database_url)
    return Database(unified, None)


class TestRestarts(RestartScenarios):
    pass


class TestReplicas(ReplicaScenarios):
    pass
