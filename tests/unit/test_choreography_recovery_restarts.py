"""A stopped choreography across restarts and replicas, on a SQLite saga log (#909)."""

from __future__ import annotations

from typing import Any

import pytest

from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._choreography_restarts import Database, ReplicaScenarios, RestartScenarios


@pytest.fixture
def database(tmp_path) -> Database:
    async def unified() -> Any:
        log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
        return {"saga_log": log}, log.close

    return Database(unified, None)


class TestRestarts(RestartScenarios):
    pass


class TestReplicas(ReplicaScenarios):
    pass
