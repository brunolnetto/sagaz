"""Forward recovery handlers on PostgreSQL: the after-a-pivot check and the stop (#905).

The stop path of tests/unit/test_choreography_recovery_handlers.py against the PostgreSQL
participant state and the unified state on the PostgreSQL saga log: the pivot notice is
read back from the state, the stop is recorded there, and a redelivery of the stopped
event keeps the same stop. Runs against the PostgreSQL container, or the server in
``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

import sagaz.choreography._recovering as _recovering
from sagaz import RecoveryAction
from sagaz.choreography import COMPENSATE, Event
from sagaz.choreography.state import ParticipantState
from tests.integration.test_choreography_stops_postgresql import _new_database, make_state
from tests.unit.test_choreography_recovery_handlers import Run, Shop

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture
def database_url(postgres_container):
    """A database of its own: every test runs transaction ``t-1``."""
    url, drop = _new_database(postgres_container)
    yield url
    drop()


@pytest.fixture(params=["state", "unified"])
async def backend(request, database_url) -> AsyncIterator[dict[str, Any]]:
    made, close = make_state(request.param, database_url)
    if request.param == "state":
        yield {"state": made}
    else:
        yield {"saga_log": made.log}  # type: ignore[attr-defined]
    await close()


def shop(answer: Any) -> Shop:
    return Shop([answer], failures=99)


def on(backend: dict[str, Any], shop: Shop) -> Run:
    """A run whose relay publishes one message at a time, in the order written.

    The relay publishes a batch concurrently: the pivot notice and the event after it
    could then be handled at once, and a failure that comes before the notice is
    recorded compensates (ADR-045, section 1). One at a time keeps a transaction's order,
    as a broker partition does.
    """
    run = Run(shop, **backend)
    if run.engine.relay is not None:
        run.engine.relay.worker.config.batch_size = 1
    return run


class TestStopOnPostgreSQL:
    @pytest.mark.parametrize(
        ("answer", "reason"),
        [
            (RecoveryAction.MANUAL_INTERVENTION, "manual_intervention"),
            ((RecoveryAction.RETRY_WITH_ALTERNATE, "x"), "invalid_answer"),
            (RecoveryAction.RETRY, "retries_exhausted"),
        ],
    )
    async def test_a_failure_after_the_pivot_stops(self, backend, answer, reason, monkeypatch):
        seen: list[str] = []

        async def stopped(saga: Any, stop: Any) -> None:
            seen.append(stop.stop_id)

        monkeypatch.setattr(_recovering, "stopped", stopped)
        run = on(backend, shop(answer))
        assert await run.go() == "executing"
        state: ParticipantState = run.state
        (stop,) = await state.stops("shipping", "t-1")
        assert (stop.reason, stop.open) == (reason, True)
        assert seen == [stop.stop_id]
        assert run.of(COMPENSATE) == []

        async def run_handler(event: Event) -> None:
            msg = "a stopped event is not handled again"
            raise AssertionError(msg)

        (captured,) = run.of("payment.captured")
        assert await _recovering.deliver(run.shop.shipping, captured, run_handler, 1) == (
            "stopped",
            None,
        )
        assert seen == [stop.stop_id, stop.stop_id]
        assert len(await state.stops("shipping", "t-1")) == 1

    async def test_before_the_pivot_it_compensates(self, backend):
        run = on(backend, Shop([RecoveryAction.MANUAL_INTERVENTION], failures=99, pivot=False))
        assert await run.go() == "rolled_back"
        assert run.shop.asked == []
        assert await run.state.stops("shipping", "t-1") == []

    async def test_a_retry_recovers(self, backend):
        run = on(backend, Shop([RecoveryAction.RETRY]))
        assert await run.go() == "completed"
        assert len(run.shop.asked) == 1
