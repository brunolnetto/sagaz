"""The operator API of a saga stopped for forward recovery (#717, #835).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve":
``Saga.resume_forward``, ``Saga.pending_steps`` and ``Saga.resolve``, on the classic saga
storage and the unified saga log, in memory and on SQLite. The engine under them is
covered by ``test_forward_resume_engine.py``, whose saga and layouts these tests reuse.
"""

from __future__ import annotations

import asyncio

import pytest

from sagaz import SagaFailedError, SagaStatus
from sagaz.core.decorators._recovery_claim import (
    CLAIM_RECORD_NAME,
    RecoveryClaim,
    claim_id,
    stop_of,
)
from sagaz.core.decorators._resolve import resolve_stored
from sagaz.core.events import SagaResolved
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.event_store._summary import load_projection
from sagaz.core.storage.event_store.memory import InMemoryEventStore
from sagaz.core.storage.saga_log import (
    ConcurrencyError,
    InMemorySagaLogStore,
    NotAwaitingRecoveryError,
)
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.tenant import tenant_scope
from tests.unit.core.test_forward_resume_engine import (  # noqa: F401 - the fixture
    STOPPED,
    Layout,
    World,
    layout,
    order,
    stop,
)


def classic() -> Layout:
    return Layout("classic-memory", storage=InMemorySagaStorage())


class TestResumeForward:
    async def test_runs_the_pending_steps_with_the_context_given(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        world.ship_fails = 0

        result = await order(world, layout).resume_forward(
            "o-1", context={"carrier": "backup"}, resumed_by="ops", note="truck broke"
        )

        assert world.calls == ["ship", "notify"]
        assert result["carrier_used"] == "backup"
        assert await layout.status() == "completed"

    async def test_a_single_step_name_is_one_skip(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()

        await order(world, layout).resume_forward("o-1", skip="ship", resumed_by="ops")

        assert world.calls == ["notify"]

    async def test_refuses_a_saga_that_is_not_stopped(self, layout):
        world = World(ship_fails=0)
        await order(world, layout).run({"order": 7}, saga_id="o-1")

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resume_forward("o-1", resumed_by="ops")

    async def test_refuses_a_partially_committed_saga(self, layout):
        world = World()
        failed = await stop(world, layout, handler=False)
        assert failed.status == SagaStatus.PARTIALLY_COMMITTED

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resume_forward("o-1", resumed_by="ops")

    async def test_an_unknown_saga_is_a_value_error(self, layout):
        with pytest.raises(ValueError, match="no stored state"):
            await order(World(), layout).resume_forward("nope", resumed_by="ops")

    async def test_a_saga_that_stops_again_can_be_resumed_again(self, layout):
        world = World()
        await stop(world, layout)
        with pytest.raises(SagaFailedError) as again:
            await order(world, layout).resume_forward("o-1", resumed_by="a")
        assert again.value.status == STOPPED
        world.ship_fails = 0

        await order(world, layout).resume_forward("o-1", resumed_by="b")

        assert await layout.status() == "completed"

    async def test_runs_as_the_tenant_given(self):
        layout = classic()
        world = World()
        with pytest.raises(SagaFailedError):
            await order(world, layout).run({"order": 7}, saga_id="o-1", tenant="acme")
        world.ship_fails = 0

        with pytest.raises(ValueError, match="no stored state"):  # not the ambient tenant's
            await order(world, layout).resume_forward("o-1", resumed_by="ops")
        result = await order(world, layout).resume_forward("o-1", resumed_by="ops", tenant="acme")

        assert result["tenant_id"] == "acme"
        with tenant_scope("acme"):
            assert await layout.status() == "completed"


class TestPendingSteps:
    async def test_lists_what_a_resume_would_run(self, layout):
        world = World()
        await stop(world, layout)

        assert await order(world, layout).pending_steps("o-1") == ["ship", "notify"]
        assert await layout.status() == STOPPED.value  # nothing ran, nothing was recorded

    async def test_as_the_tenant_given(self):
        layout = classic()
        world = World()
        with pytest.raises(SagaFailedError):
            await order(world, layout).run({"order": 7}, saga_id="o-1", tenant="acme")

        steps = await order(world, layout).pending_steps("o-1", tenant="acme")

        assert steps == ["ship", "notify"]


class TestOneOperatorWins:
    async def test_two_resumes_on_the_classic_storage(self, layout):
        if layout.unified:
            pytest.skip("the unified log's guard: test_forward_resume_engine.py")
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        world.calls.clear()

        outcomes = await asyncio.gather(
            order(world, layout).resume_forward("o-1", resumed_by="a"),
            order(world, layout).resume_forward("o-1", resumed_by="b"),
            return_exceptions=True,
        )

        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], NotAwaitingRecoveryError)
        assert world.calls == ["ship", "notify"]  # the steps ran once

    async def test_a_resume_and_a_resolution_at_once(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0

        outcomes = await asyncio.gather(
            order(world, layout).resume_forward("o-1", resumed_by="a"),
            order(world, layout).resolve("o-1", resolution="completed", resolved_by="b"),
            return_exceptions=True,
        )

        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], ConcurrencyError)  # NotAwaitingRecoveryError, or its parent
        assert await layout.status() == "completed"

    async def test_a_refused_skip_gives_the_claim_back(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0

        with pytest.raises(ValueError, match="cannot skip"):
            await order(world, layout).resume_forward("o-1", skip=["reserve"], resumed_by="a")
        await order(world, layout).resume_forward("o-1", resumed_by="b")

        assert await layout.status() == "completed"

    async def test_a_claim_on_a_stale_read_is_given_back(self):
        layout = classic()
        await stop(World(), layout)
        storage = layout.storage
        state = await storage.load_saga_state("o-1")
        claim = await RecoveryClaim.acquire(storage, "o-1", decision="resume", by="a")
        assert claim.stop == stop_of(state) != ""

        with pytest.raises(NotAwaitingRecoveryError, match="another operator"):
            await RecoveryClaim.acquire(storage, "o-1", decision="resolve", by="b")
        record = await storage.load_saga_state(claim_id("o-1", claim.stop))
        assert record["saga_name"] == CLAIM_RECORD_NAME
        assert record["context"]["by"] == "a"

        await claim.release_if_undecided()  # the stop is still open: nothing was decided
        assert await storage.load_saga_state(claim.record_id) is None

    async def test_a_record_without_a_stop_id_has_one_claim(self):
        state = {
            "status": "forward_recovery",
            "metadata": {"forward_recovery": {"failed_step": "s"}},
        }
        assert stop_of(state) == "unnumbered:s"
        assert stop_of({"status": "forward_recovery"}) == "unnumbered:"


class TestResolve:
    @pytest.mark.parametrize("resolution", ["completed", "partially_committed"])
    async def test_ends_the_saga_in_the_resolution(self, layout, resolution):
        world = World()
        await stop(world, layout)
        world.calls.clear()

        event = await order(world, layout).resolve(
            "o-1", resolution=resolution, resolved_by="ops", note="done by hand", replayed_as="r-9"
        )

        assert world.calls == []  # nothing runs
        assert event.resolution == resolution
        assert await layout.status() == resolution
        if layout.unified:
            events = await layout.log.events("o-1")
            resolved = [e for e in events if e.event_type == "SagaResolved"]
            assert resolved[0].payload["replayed_as"] == "r-9"
            projection = await load_projection(SagaLogEventStore(layout.log), "o-1")
            assert projection.status == resolution
        else:
            state = await layout.storage.load_saga_state("o-1")
            assert state["metadata"]["resolved"]["resolved_by"] == "ops"
            assert state["context"]["charged"] is True  # the stored run is kept

    async def test_a_second_resolution_is_refused(self, layout):
        world = World()
        await stop(world, layout)
        await order(world, layout).resolve("o-1", resolution="completed", resolved_by="a")

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resolve("o-1", resolution="completed", resolved_by="b")

    async def test_a_resolved_saga_is_not_resumed(self, layout):
        world = World()
        await stop(world, layout)
        await order(world, layout).resolve("o-1", resolution="partially_committed", resolved_by="a")

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resume_forward("o-1", resumed_by="b")

    async def test_refuses_an_unknown_resolution_before_anything(self, layout):
        world = World()
        await stop(world, layout)

        with pytest.raises(ValueError, match="resolution must be one of"):
            await order(world, layout).resolve("o-1", resolution="rolled_back", resolved_by="a")
        assert await layout.status() == STOPPED.value

    async def test_refuses_a_saga_that_is_not_stopped(self, layout):
        world = World(ship_fails=0)
        await order(world, layout).run({"order": 7}, saga_id="o-1")

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resolve("o-1", resolution="completed", resolved_by="a")

    async def test_an_unknown_saga_is_a_value_error(self, layout):
        with pytest.raises(ValueError, match="no stored state"):
            await order(World(), layout).resolve("nope", resolution="completed", resolved_by="a")

    async def test_a_replay_id_must_be_a_string(self):
        with pytest.raises(TypeError, match="replayed_as"):
            await order(World(), classic()).resolve(
                "o-1", resolution="completed", resolved_by="a", replayed_as=7
            )

    async def test_records_in_an_adr_033_event_store_after_the_classic_record(self):
        layout = classic()
        events = InMemoryEventStore()
        world = World()
        await stop(world, layout, storage_strategy="event_sourced", event_store=events)

        await order(world, layout, storage_strategy="event_sourced", event_store=events).resolve(
            "o-1", resolution="completed", resolved_by="ops"
        )

        projection = await load_projection(events, "o-1")
        assert projection.status == "completed"
        assert await layout.status() == "completed"

    async def test_a_classic_record_beside_the_unified_log_follows_it(self):
        log, storage = InMemorySagaLogStore(), InMemorySagaStorage()
        layout = Layout("unified-memory", storage=storage, log=log)
        world = World()
        await stop(world, layout)
        assert (await storage.load_saga_state("o-1"))["status"] == STOPPED.value

        await order(world, layout).resolve("o-1", resolution="completed", resolved_by="ops")

        assert (await log.get_transaction("o-1")).status == "completed"
        assert str((await storage.load_saga_state("o-1"))["status"]) == "completed"


class TestResolveStored:
    async def test_needs_a_store(self):
        with pytest.raises(ValueError, match="needs SagaConfig.storage"):
            await resolve_stored("o-1", resolution="completed", resolved_by="a")

    async def test_on_the_log_alone(self):
        log = InMemorySagaLogStore()
        layout = Layout("unified-memory", log=log)
        await stop(World(), layout)

        event = await resolve_stored(
            "o-1", resolution="completed", resolved_by="a", event_store=SagaLogEventStore(log)
        )

        assert isinstance(event, SagaResolved)
        assert event.saga_name == "order"
        assert (await log.get_transaction("o-1")).status == "completed"
