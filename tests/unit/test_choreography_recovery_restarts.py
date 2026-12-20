"""A stopped choreography across restarts and replicas, on SQLite (#909)."""

from __future__ import annotations

from typing import Any

import pytest

from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._choreography_restarts import Database, ReplicaScenarios, RestartScenarios


@pytest.fixture(params=["state", "unified"])
def database(request, tmp_path) -> Database:
    async def state() -> Any:
        made = SQLiteParticipantState(str(tmp_path / "state.db"))
        return {"state": made}, made.close

    async def unified() -> Any:
        log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
        return {"saga_log": log}, log.close

    if request.param == "state":
        return Database(state, f"sqlite://{tmp_path / 'sagas.db'}")
    return Database(unified, None)


class TestRestarts(RestartScenarios):
    pass


class TestReplicas(ReplicaScenarios):
    pass
