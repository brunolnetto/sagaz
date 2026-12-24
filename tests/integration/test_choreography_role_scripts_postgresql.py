"""Role scripts as participants on a PostgreSQL saga log (#757).

The scenarios of ``tests/unit/test_choreography_role_scripts.py`` (SQLite there), against
the PostgreSQL container or the server in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

import pytest

from sagaz.choreography import COMPENSATE, Event
from sagaz.choreography.state import SagaLogParticipantState
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.integration.test_choreography_stops_postgresql import _new_database
from tests.unit.test_choreography_role_scripts import Inventory, Run, Shop, one_process

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture
def database_url(postgres_container):
    """A database of its own for each test."""
    url, drop = _new_database(postgres_container)
    yield url
    drop()


@pytest.fixture
async def state(database_url):
    log = PostgreSQLSagaLogStore(database_url)
    yield SagaLogParticipantState(log)
    await log.close()


async def test_the_transaction_completes_and_every_action_runs_once(state):
    shop = Shop()
    run = Run(shop, state=state)
    assert await run.go() == "completed"
    assert sorted(shop.done) == ["charge", "record", "reserve", "ship"]


async def test_a_retried_handler_emits_the_next_event_once(state):
    shop = Shop(fails={"charge": 1})
    run = Run(shop, max_retries=1, state=state)
    assert await run.go() == "completed"
    assert run.published("payment.captured") == 1


async def test_after_the_pivot_its_ancestors_are_kept(state):
    shop = Shop(fails={"ship": 1})
    assert await Run(shop, state=state).go() == "partially_committed"
    assert shop.undone == []


async def test_a_handler_that_returns_none_rolls_back(state):
    shop = Shop(returns={"charge": None})
    run = Run(shop, state=state)
    assert await run.go() == "rolled_back"
    assert "ContractViolationError" in run.compensation_reason()
    assert shop.undone == ["reserve"]


async def test_new_objects_over_the_same_database_compensate_from_the_ledger(database_url, state):
    before = Shop()
    await one_process(database_url, Inventory(before), Event("order.created", saga_id="t-2"))
    assert before.done == ["reserve"]

    after = Shop()
    await one_process(database_url, Inventory(after), Event(COMPENSATE, saga_id="t-2"))
    assert after.undone == ["reserve"]
