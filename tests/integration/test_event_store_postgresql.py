"""The ADR-033 event store view of a PostgreSQL saga log, with real sagas (#57, ADR-041).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``,
in a database of its own.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz import Saga
from sagaz.core.config import SagaConfig
from sagaz.projections import build_projection, load_projection

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_events_{uuid4().hex[:8]}"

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


@pytest.fixture
async def view(database_url):
    """The event store view on a PostgreSQL saga log: where sagas record since 3.0."""
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    log = PostgreSQLSagaLogStore(database_url)
    yield SagaLogEventStore(log)
    await log.close()


def chain_saga(steps: int, view, threshold: int) -> Saga:
    """An imperative saga of ``steps`` chained steps, each adding one context key."""
    config = SagaConfig(
        saga_log=view.log, snapshot_threshold=threshold, metrics=False, logging=False
    )
    saga = Saga(name="chain", config=config)
    for i in range(steps):

        async def step(ctx, i=i):
            return {f"k{i}": i}

        saga.add_step(f"s{i}", step, depends_on=[f"s{i - 1}"] if i else None)
    return saga


async def test_100_events_project_to_the_stored_state(view):
    saga_id = f"hundred-{uuid4().hex[:6]}"
    await chain_saga(98, view, threshold=50).run({}, saga_id=saga_id)
    events = await view.load_stream(saga_id)
    stored = await view.log.get_transaction(saga_id)

    # Sequences are log positions: on the kernel shell the journal rows take some (#1119).
    sequences = [e.sequence for e in events]
    assert len(sequences) == 100
    assert sequences == sorted(set(sequences))
    state = await load_projection(view, saga_id)
    assert state == build_projection(saga_id, events)
    assert state.status == stored.status == "completed"
    assert all(stored.context[key] == value for key, value in state.context.items())
    assert len(state.steps) == 98
    assert (await view.load_latest_snapshot(saga_id)).sequence == sequences[-1]


async def test_load_uses_the_snapshot_and_the_tail(view, monkeypatch):
    store = view
    saga_id = f"tail-{uuid4().hex[:6]}"
    await chain_saga(11, store, threshold=10).run({}, saga_id=saga_id)  # 13 events

    stream = await store.load_stream(saga_id)
    tails = []
    original = store.load_stream_after

    async def spy(saga, after):
        tail = await original(saga, after)
        tails.append((after, len(tail)))
        return tail

    monkeypatch.setattr(store, "load_stream_after", spy)
    state = await load_projection(store, saga_id)

    assert tails == [(stream[9].sequence, 3)]  # the snapshot at the tenth event
    assert state == build_projection(saga_id, stream)
    assert (state.status, state.last_sequence) == ("completed", stream[-1].sequence)


@pytest.mark.parametrize("stops", [False, True])
async def test_pivot_outcomes_project_through_snapshots(view, stops):
    """#721: the two pivot outcomes survive a PostgreSQL snapshot and its tail."""
    from sagaz import RecoveryAction
    from tests.unit.core.test_pivot_lifecycle_projection import fail, order

    saga_id = f"pivot-{uuid4().hex[:6]}"
    answers = [RecoveryAction.MANUAL_INTERVENTION] if stops else None
    await fail(order(view, answers, threshold=2), saga_id=saga_id)
    assert await view.load_latest_snapshot(saga_id) is not None
    loaded = await load_projection(view, saga_id)
    assert loaded == build_projection(saga_id, await view.load_stream(saga_id))
    assert loaded.pivot_steps == ["charge"]
    if stops:
        assert (loaded.status, loaded.ended, loaded.finished_at) == (
            "forward_recovery",
            False,
            None,
        )
        assert (loaded.recovery_reason, loaded.recovery_attempts) == ("manual_intervention", 1)
    else:
        assert (loaded.status, loaded.ended) == ("partially_committed", True)
        assert loaded.kept_steps == ["reserve", "charge"]
