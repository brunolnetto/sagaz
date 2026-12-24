"""Event-sourced saga storage (ADR-033, #57)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from prometheus_client import REGISTRY

from sagaz import Saga, action, compensate
from sagaz.core.config import SagaConfig
from sagaz.core.events import (
    SagaCompleted,
    SagaEvent,
    SagaStarted,
    StepExecuted,
    StepFailed,
    UnrecognizedEvent,
    event_class,
    json_safe,
)
from sagaz.core.exceptions import SagaFailedError
from sagaz.core.storage.event_store import (
    InMemoryEventStore,
    SagaEventRecorder,
    SagaSnapshot,
    create_event_store,
    event_sourcing_settings,
)
from sagaz.core.storage.event_store import recorder as recorder_module
from sagaz.core.storage.event_store.sqlite import SQLiteEventStore
from sagaz.core.tenant import system_scope, tenant_scope
from sagaz.projections import SagaSummaryProjection, build_projection, load_projection


def _sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryEventStore()
        return
    async with SQLiteEventStore(str(tmp_path / "events.db")) as sqlite_store:
        yield sqlite_store


def make_saga(log, *, threshold=50, fail_charge=False, fail_release=False, slow=False):
    """An order saga recorded on the saga log *log*."""

    class OrderSaga(Saga):
        saga_name = "order"

        class Meta:
            saga_log = log
            snapshot_threshold = threshold

        @action("reserve")
        async def reserve(self, ctx):
            return {"reserved": ctx["order_id"]}

        @compensate("reserve")
        async def release(self, ctx):
            if fail_release:
                msg = "warehouse offline"
                raise RuntimeError(msg)

        @action("charge", depends_on=["reserve"], timeout_seconds=0.05 if slow else 60)
        async def charge(self, ctx):
            if slow:
                await asyncio.sleep(1)
            if fail_charge:
                msg = "card declined"
                raise ValueError(msg)
            return {"charged": 40}

    return OrderSaga()


def types(events):
    return [e.event_type for e in events]


class TestEvents:
    def test_round_trip_keeps_identity_time_and_payload(self):
        event = StepExecuted(
            "s-1",
            sequence=3,
            saga_name="order",
            tenant_id="acme",
            metadata={"k": 1},
            step_name="charge",
            step_result={"at": datetime(2026, 1, 1, tzinfo=UTC)},
            duration_ms=1.5,
        )
        restored = SagaEvent.from_dict(event.to_dict())
        assert restored.event_id == event.event_id
        assert restored.occurred_at == event.occurred_at
        assert (restored.sequence, restored.tenant_id, restored.metadata) == (3, "acme", {"k": 1})
        assert restored.step_result == {"at": "2026-01-01T00:00:00+00:00"}
        assert restored.event_type == "StepExecuted" == event_class("StepExecuted").event_type

    def test_unknown_types_survive_a_round_trip(self):
        data = {**SagaStarted("s").to_dict(), "event_type": "FromTheFuture", "payload": {"x": 1}}
        event = SagaEvent.from_dict(data)
        assert isinstance(event, UnrecognizedEvent)
        assert (event.original_type, event.data) == ("FromTheFuture", {"x": 1})
        assert event.to_dict()["event_type"] == "FromTheFuture"

    def test_minimal_payloads_get_defaults(self):
        event = SagaEvent.from_dict({"event_type": "SagaStarted", "saga_id": "s"})
        assert (event.sequence, event.tenant_id, event.initial_context) == (0, "default", {})
        naive = SagaEvent.from_dict({"saga_id": "s", "occurred_at": "2026-01-01T00:00:00"})
        assert naive.occurred_at.tzinfo is UTC

    def test_json_safe_stringifies_unknown_objects(self):
        assert json_safe({"o": object, "s": {1}}) == {"o": str(object), "s": [1]}


class TestStores:
    async def test_streams_are_numbered_per_saga(self, store):
        for saga_id in ("a", "b", "a"):
            await store.append(SagaStarted(saga_id))
        assert [e.sequence for e in await store.load_stream("a")] == [1, 2]
        assert [e.sequence for e in await store.load_stream("b")] == [1]
        assert [e.sequence for e in await store.load_stream_after("a", 1)] == [2]
        assert await store.load_stream("missing") == []

    async def test_concurrent_appends_get_distinct_sequences(self, store):
        await asyncio.gather(*(store.append(StepFailed("a", step_name=str(i))) for i in range(20)))
        assert [e.sequence for e in await store.load_stream("a")] == list(range(1, 21))

    async def test_latest_snapshot_wins(self, store):
        assert await store.load_latest_snapshot("a") is None
        await store.save_snapshot(SagaSnapshot("a", 10, {"n": 10}))
        await store.save_snapshot(SagaSnapshot("a", 20, {"n": 20}))
        await store.save_snapshot(SagaSnapshot("a", 20, {"n": 21}))  # replaces
        latest = await store.load_latest_snapshot("a")
        assert (latest.sequence, latest.state) == (20, {"n": 21})

    async def test_tenants_are_isolated(self, store):
        with tenant_scope("acme"):
            await store.append(SagaStarted("a", tenant_id="acme"))
            await store.save_snapshot(SagaSnapshot("a", 1, {}, "acme"))
        with tenant_scope("globex"):
            await store.append(SagaStarted("a", tenant_id="globex"))
            assert [e.tenant_id for e in await store.load_stream("a")] == ["globex"]
            assert await store.load_latest_snapshot("a") is None
        with tenant_scope("acme"):
            assert [e.sequence for e in await store.load_stream("a")] == [1]
        with system_scope():
            assert sorted(e.tenant_id for e in await store.load_stream("a")) == ["acme", "globex"]

    async def test_a_tenant_cannot_write_for_another(self, store):
        with tenant_scope("acme"), pytest.raises(Exception, match="globex"):
            await store.append(SagaStarted("a", tenant_id="globex"))

    def test_factory(self, tmp_path):
        assert isinstance(create_event_store("memory://"), InMemoryEventStore)
        sqlite_store = create_event_store(f"sqlite://{tmp_path / 'e.db'}")
        assert sqlite_store.db_path == str(tmp_path / "e.db")
        assert create_event_store("sqlite://").db_path == ":memory:"
        assert type(create_event_store("postgresql://u@h/db")).__name__ == "PostgreSQLEventStore"
        with pytest.raises(ValueError, match="Unsupported"):
            create_event_store("mongodb://x")


class TestRemovedInThree:
    """``storage_strategy="event_sourced"`` was removed in 3.0.0: the log records events."""

    def test_the_config_refuses_it(self):
        with pytest.raises(ValueError, match="removed in 3.0.0"):
            SagaConfig(storage_strategy="event_sourced", event_store="memory://")

    def test_a_saga_meta_refuses_it(self):
        class Sourced(Saga):
            class Meta:
                storage_strategy = "event_sourced"

        with pytest.raises(ValueError, match="removed in 3.0.0"):
            event_sourcing_settings(Sourced(name="s", config=SagaConfig()))

    def test_every_saga_records_on_the_saga_log(self):
        config = SagaConfig(metrics=False, logging=False)
        store, threshold = event_sourcing_settings(Saga(name="plain", config=config))
        assert store.log is config.default_saga_log
        assert threshold == 50


class TestProjection:
    def test_round_trip_and_idempotent_apply(self):
        events = [
            SagaStarted("p", sequence=1, initial_context={"a": 1}),
            StepExecuted("p", sequence=2, step_name="s", step_result=5),
        ]
        projection = build_projection("p", events)
        projection.apply(events[1])  # already applied
        assert projection.event_count == 2
        restored = SagaSummaryProjection.from_dict({**projection.to_dict(), "extra": 1})
        assert restored == projection

    async def test_load_projection_of_unknown_saga(self):
        assert await load_projection(InMemoryEventStore(), "none") is None
