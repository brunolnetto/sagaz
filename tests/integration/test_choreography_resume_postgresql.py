"""Resuming and resolving a stopped choreography on PostgreSQL (#907, ADR-045).

The participant state and the unified saga log: one answer wins a stop whatever replica
receives the request, and the deadline waits with it. Runs against the PostgreSQL
container, or the server in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

import sagaz.choreography._lateness as _lateness
from sagaz import RecoveryAction
from sagaz.choreography.events import RESOLVED, RESUMED
from sagaz.core.storage.saga_log import STATUS_CHANGED
from tests.integration.test_choreography_recovery_postgresql import (
    backend,  # noqa: F401 - the fixture
    database_url,  # noqa: F401 - the fixture
)
from tests.unit.test_choreography_recovery_handlers import Shop
from tests.unit.test_choreography_resume_resolve import Desk, stopping, two_stops

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

MANUAL = RecoveryAction.MANUAL_INTERVENTION


async def test_a_resume_completes_the_transaction(backend):  # noqa: F811
    async with Desk(Shop([MANUAL], needs_backup=True), **backend) as desk:
        await desk.begin()
        assert await desk.status() == "forward_recovery"
        await desk.resume(data_update={"carrier": "backup"})
        assert await desk.status() == "completed"


async def test_a_resolution_ends_it(backend):  # noqa: F811
    async with Desk(stopping(), **backend) as desk:
        await desk.begin()
        await desk.resolve("partially_committed")
        assert await desk.status() == "partially_committed"
        assert await desk.shop.orders._state.deadline("orders", "t-1") is None
        if "saga_log" in backend:
            row = await backend["saga_log"].get_transaction("t-1")
            assert (row.status, row.ended_at is not None) == ("partially_committed", True)
            changes = [
                e.payload["status"]
                for e in await backend["saga_log"].events("t-1")
                if e.event_type == STATUS_CHANGED
            ]
            assert changes == ["forward_recovery", "partially_committed"]


async def test_of_concurrent_answers_one_wins(backend):  # noqa: F811
    async with Desk(Shop([MANUAL]), **backend) as desk:
        await desk.begin()
        requests = [desk.resume_request() for _ in range(8)]
        requests += [desk.resolve_request() for _ in range(8)]
        dispatch = desk.engine._dispatcher.dispatch
        await asyncio.gather(*(dispatch(desk.shop.shipping, r) for r in requests))
        await desk.relayed()
        facts = desk.of(RESUMED) + desk.of(RESOLVED)
        assert len(facts) == 1
        assert desk.refusals() == ["already_answered"] * 15
        assert len(desk.shop.shipped) == (2 if desk.of(RESUMED) else 1)


async def test_the_deadline_resumes_with_the_last_stop(backend, monkeypatch):  # noqa: F811
    async with Desk(two_stops(), **backend) as desk:
        await desk.begin()
        state = desk.shop.orders._state
        before = await state.deadline("orders", "t-1")
        assert before is not None
        assert before.suspended_at is not None
        later = before.suspended_at + timedelta(minutes=30)
        monkeypatch.setattr(_lateness, "utcnow", lambda: later)
        await desk.resume(desk.stop_notice("invoicing"), data_update={"fixed": True})
        assert await desk.expired() == 0
        await desk.resume(desk.stop_notice("shipping"), skip=True)
        after = await state.deadline("orders", "t-1")
        assert after is not None
        assert after.due_at - before.due_at >= timedelta(minutes=29, seconds=59)
        assert await desk.expired() == 1
