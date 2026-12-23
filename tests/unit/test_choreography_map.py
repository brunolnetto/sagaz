"""The map of a choreography across services: views, cycles, drift, CLI, monitor (#753, #754)."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from click.testing import CliRunner

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    on_event,
)
from sagaz.choreography._observed import EdgeRecorder, Observation, ObservedEdge
from sagaz.choreography.map import DRIFT_KINDS, load_map
from sagaz.choreography.protocol import Choreography, Role
from sagaz.choreography.registry import (
    InMemoryManifestRegistry,
    Manifest,
    StorageManifestRegistry,
)
from sagaz.core.exceptions import SagaDefinitionError

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

CHECKOUT = Choreography(
    "checkout",
    version="1.0.0",
    roles={
        "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(handles={"stock.reserved": {"payment.done"}}),
    },
    completion_events={"order.completed"},
)


class Orders(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="orders")

    @on_event("payment.done")
    async def done(self, event: Event) -> None:
        await self.emit("order.completed", {})


class Inventory(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="inventory")

    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        await self.emit("stock.reserved", {})

    from sagaz.choreography import compensate

    @compensate("order.created")
    async def release(self, event: Event) -> None: ...


class Payments(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="payments")

    @on_event("stock.reserved")
    async def pay(self, event: Event) -> None:
        await self.emit("payment.done", {})


class Deployment:
    """Three services on one bus, each with its engine, and a tracker; one registry."""

    def __init__(self, registry: Any, choreography: Choreography = CHECKOUT) -> None:
        self.bus = EventBus()
        self.registry = registry
        self.engines = {}
        for service, participant in (
            ("shop", Orders()),
            ("stock", Inventory()),
            ("pay", Payments()),
        ):
            engine = ChoreographyEngine(
                self.bus, choreography=choreography, service=service, registry=registry
            )
            engine.register(participant)
            self.engines[service] = engine
        self.orders = self.engines["shop"].get_saga(next(iter(self.engines["shop"]._sagas)))
        self.tracker = ChoreographyTracker(self.bus, choreography=choreography, registry=registry)

    async def __aenter__(self) -> Deployment:
        await self.tracker.start()
        for engine in self.engines.values():
            await engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        for engine in self.engines.values():
            await engine.stop()
        await self.tracker.stop()


class TestRecorder:
    def test_it_counts_entry_and_handler_edges(self):
        recorder = EdgeRecorder()
        first = Event("order.created", {}, saga_id="t", source="orders")
        recorder.note(first, T0)
        second = Event(
            "stock.reserved", {}, saga_id="t", source="inventory", causation_id=first.event_id
        )
        recorder.note(second, T0)
        recorder.note(replace(second, event_id="other"), T0 + timedelta(seconds=1))
        edges = {e.key: e for e in recorder.edges()}
        assert edges[("orders", None, "order.created")].count == 1
        again = edges[("inventory", "order.created", "stock.reserved")]
        assert (again.count, again.last_seen) == (2, T0 + timedelta(seconds=1))

    def test_control_events_unknown_causes_and_sourceless_events_are_not_edges(self):
        recorder = EdgeRecorder(remembered=1)
        recorder.note(Event("choreography.compensate", {}, saga_id="t", source="x"))
        recorder.note(Event("order.created", {}, saga_id="t"))  # no source
        old = Event("a", {}, saga_id="t", source="p")
        recorder.note(old)
        recorder.note(Event("b", {}, saga_id="t", source="q"))  # forgets a's type
        recorder.note(Event("c", {}, saga_id="t", source="r", causation_id=old.event_id))
        assert [e.key for e in recorder.edges()] == [("p", None, "a"), ("q", None, "b")]


class TestMap:
    async def test_a_consistent_deployment_has_three_matching_views_and_no_drift(self):
        registry = InMemoryManifestRegistry()
        async with Deployment(registry) as deployment:
            await deployment.orders.begin("order.created", {})
        found = await load_map(registry, "checkout")
        # Stopped engines withdrew their manifests: read it while they run instead.
        assert found.registered.nodes == {}
        registry = InMemoryManifestRegistry()
        async with Deployment(registry) as deployment:
            await deployment.orders.begin("order.created", {})
            await deployment.tracker.observing.publish()
            found = await load_map(registry, "checkout")
        assert found.definition == CHECKOUT  # the engines published it
        assert set(found.registered.nodes) == {"orders", "inventory", "payments"}
        assert found.registered.nodes["inventory"].services == ["stock"]
        assert set(found.observed.edges()) == {
            ("orders", None, "order.created"),
            ("inventory", "order.created", "stock.reserved"),
            ("payments", "stock.reserved", "payment.done"),
            ("orders", "payment.done", "order.completed"),
        }
        assert set(found.observed.edges()) == set(found.declared.edges())
        assert found.drift() == ()
        assert found.cycles() == {"declared": (), "registered": (), "observed": ()}
        data = found.to_dict()
        assert set(data["views"]) == {"declared", "registered", "observed"}
        assert data["views"]["registered"]["inventory"]["instances"][0]["service"] == "stock"
        assert "orders" in found.registered.to_mermaid()

    async def test_drift_against_the_declared_view(self):
        registry = InMemoryManifestRegistry(clock=lambda: T0)
        base = {
            "choreography": "checkout",
            "service": "s",
            "instance": "i",
            "definition_version": "1.0.0",
            "definition_digest": CHECKOUT.digest,
            "heartbeat_at": T0,
        }
        await registry.publish(
            Manifest(
                participant="orders",
                emits=frozenset({"order.created"}),
                handles={"payment.done": frozenset({"order.completed"})},
                **base,
            )
        )
        await registry.publish(
            Manifest(
                participant="inventory",
                handles={"order.created": frozenset({"stock.held"}), "x": None},
                **base,
            )
        )
        await registry.publish(
            Manifest(participant="audit", handles={"order.created": frozenset()}, **base)
        )
        newer = Choreography.from_dict({**CHECKOUT.to_dict(), "version": "1.1.0"})
        await registry.publish(
            Manifest(
                participant="orders",
                emits=frozenset({"order.created"}),
                handles={"payment.done": frozenset({"order.completed"})},
                **{
                    **base,
                    "instance": "j",
                    "definition_version": "1.1.0",
                    "definition_digest": newer.digest,
                },
            )
        )
        await registry.publish(
            Manifest(
                participant="inventory",
                handles={"order.created": None},
                **{**base, "instance": "k", "definition_digest": "sha256:forged"},
            )
        )
        edges = (
            ObservedEdge("orders", None, "order.created", 1, T0),
            ObservedEdge("orders", None, "order.cancelled", 1, T0),
            ObservedEdge("ghost", "order.created", "boo", 1, T0),
        )
        await registry.publish_observation(Observation("checkout", "t", edges, T0))
        found = await load_map(registry, "checkout", CHECKOUT)
        kinds = {(f.kind, f.participant) for f in found.drift()}
        assert kinds == {
            ("unregistered_role", "payments"),
            ("undeclared_participant", "audit"),
            ("handler_differs", "inventory"),
            ("emission_differs", "inventory"),
            ("digest_mismatch", "inventory"),
            ("version_differs", "orders"),
            ("version_overlap", "orders"),
            ("undeclared_edge", "orders"),
            ("undeclared_edge", "ghost"),
            ("unregistered_edge", "ghost"),
        }
        assert [f.kind for f in found.drift()] == sorted(
            (f.kind for f in found.drift()), key=DRIFT_KINDS.index
        )

    async def test_the_declared_view_is_the_newest_definition_a_live_instance_runs(self):
        registry = InMemoryManifestRegistry()
        newer = Choreography.from_dict({**CHECKOUT.to_dict(), "version": "1.1.0"})
        newest = Choreography.from_dict({**CHECKOUT.to_dict(), "version": "2.0.0"})
        for definition in (CHECKOUT, newer, newest):
            await registry.publish_definition(definition)
        for instance, definition in (("a", CHECKOUT), ("b", newer)):
            await registry.publish(
                Manifest(
                    "checkout",
                    "orders",
                    "shop",
                    instance,
                    {},
                    emits=frozenset({"order.created"}),
                    definition_version=definition.version,
                    definition_digest=definition.digest,
                )
            )
        assert await registry.definition("checkout") == newer  # 2.0.0 runs nowhere
        assert await registry.definition("returns") is None

    async def test_views_and_formats_are_checked(self):
        found = await load_map(InMemoryManifestRegistry(), "nothing")
        assert found.declared is None
        with pytest.raises(ValueError, match="view must be one of"):
            found.view("planned")


CYCLIC = Choreography(
    "loop",
    roles={
        "a": Role(emits={"start"}, handles={"pong": {"ping", "done"}}),
        "b": Role(handles={"ping": {"pong"}}),
    },
    completion_events={"done"},
)


def ping_pong() -> tuple[ChoreographedSaga, ChoreographedSaga]:
    a = ChoreographedSaga(name="a").on("pong", lambda e, s: None, emits={"ping", "done"})
    b = ChoreographedSaga(name="b").on("ping", lambda e, s: None, emits={"pong"})
    return a, b


class TestCycles:
    async def test_a_cycle_across_services_is_reported_by_the_engine_that_closes_it(self, caplog):
        registry = InMemoryManifestRegistry()
        a, b = ping_pong()
        first = ChoreographyEngine(
            EventBus(), choreography=CYCLIC, service="one", registry=registry
        )
        first.register(a)
        await first.start()
        assert first.manifests.cycles == ()  # alone, a closes no cycle
        second = ChoreographyEngine(
            EventBus(), choreography=CYCLIC, service="two", registry=registry
        )
        second.register(b)
        with caplog.at_level(logging.ERROR, "sagaz.choreography"):
            await second.start()
        (cycle,) = second.manifests.cycles
        assert set(cycle.roles) == {"a", "b"}
        assert "cycle across services" in caplog.text
        assert set((await load_map(registry, "loop")).cycles()["registered"][0].events) == {
            "ping",
            "pong",
        }
        await first.stop()
        await second.stop()

    async def test_refuse_withdraws_and_raises(self):
        registry = InMemoryManifestRegistry(on_cycle="refuse")
        a, b = ping_pong()
        first = ChoreographyEngine(
            EventBus(), choreography=CYCLIC, service="one", registry=registry
        )
        first.register(a)
        await first.start()
        second = ChoreographyEngine(
            EventBus(), choreography=CYCLIC, service="two", registry=registry
        )
        second.register(b)
        with pytest.raises(SagaDefinitionError, match="close a cycle"):
            await second.start()
        assert [m.participant for m in await registry.manifests("loop")] == ["a"]
        await first.stop()

    def test_on_cycle_is_checked(self):
        with pytest.raises(SagaDefinitionError, match="on_cycle"):
            InMemoryManifestRegistry(on_cycle="ignore")


class TestTracker:
    async def test_two_trackers_observations_merge_and_a_stale_one_drops(self):
        clock = [T0]
        registry = InMemoryManifestRegistry(heartbeat=30, ttl=90, clock=lambda: clock[0])
        edge = ObservedEdge("orders", None, "order.created", 2, T0)
        await registry.publish_observation(Observation("checkout", "t1", (edge,), T0))
        later = replace(edge, count=3, last_seen=T0 + timedelta(seconds=60))
        await registry.publish_observation(
            Observation("checkout", "t2", (later,), T0 + timedelta(seconds=60))
        )
        (merged,) = await registry.observed("checkout")
        assert (merged.count, merged.last_seen) == (5, T0 + timedelta(seconds=60))
        clock[0] = T0 + timedelta(seconds=100)
        (merged,) = await registry.observed("checkout")
        assert merged.count == 3

    def test_a_registry_needs_a_choreography(self):
        with pytest.raises(SagaDefinitionError, match="choreography="):
            ChoreographyTracker(EventBus(), registry=InMemoryManifestRegistry())


# ----------------------------------------------------------------------
# The CLI and the monitor
# ----------------------------------------------------------------------


@pytest.fixture
async def published(tmp_path):
    """A running deployment publishing to a SQLite storage, read by the CLI."""
    from sagaz.core.storage import create_storage_manager

    url = f"sqlite:///{tmp_path / 'sagas.db'}"
    async with create_storage_manager(url=url) as manager:
        registry = StorageManifestRegistry(manager.saga)
        async with Deployment(registry) as deployment:
            await deployment.orders.begin("order.created", {})
            await deployment.tracker.observing.publish()
            yield url, manager


class TestCli:
    async def test_text_json_and_mermaid(self, published):
        from sagaz.cli.app import cli

        url, _ = published
        runner = CliRunner()
        text = await _invoke(runner, cli, ["choreography", "map", "checkout", "--storage-url", url])
        assert "Choreography checkout (declared 1.0.0" in text
        assert "stock/" in text
        assert "drift: none" in text
        raw = await _invoke(
            runner,
            cli,
            [
                "choreography",
                "map",
                "checkout",
                "--storage-url",
                url,
                "--format",
                "json",
                "--view",
                "observed",
            ],
        )
        data = json.loads(raw)
        assert list(data["views"]) == ["observed"]
        mermaid = await _invoke(
            runner,
            cli,
            [
                "choreography",
                "map",
                "checkout",
                "--storage-url",
                url,
                "--format",
                "mermaid",
                "--view",
                "registered",
            ],
        )
        assert mermaid.startswith("%% checkout: registered\nflowchart LR")

    async def test_a_definition_from_a_file_or_a_module(self, published, tmp_path):
        from sagaz.cli._choreography_map_cmd import load_definition

        path = tmp_path / "checkout.json"
        path.write_text(json.dumps(CHECKOUT.to_dict()))
        assert load_definition(str(path)) == CHECKOUT
        assert load_definition(f"{__name__}:CHECKOUT") == CHECKOUT
        import click

        with pytest.raises(click.BadParameter, match="module:attribute"):
            load_definition("nothing-here")
        with pytest.raises(click.BadParameter, match="not a Choreography"):
            load_definition(f"{__name__}:T0")


async def _invoke(runner: CliRunner, cli: Any, args: list[str]) -> str:
    import asyncio

    result = await asyncio.to_thread(runner.invoke, cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


class TestMonitor:
    async def test_the_map_route(self, published):
        from fastapi.testclient import TestClient

        from sagaz.visualization.server import create_app

        _, manager = published
        app = create_app(analytics_storage=manager)
        with TestClient(app) as client:
            data = client.get("/api/v1/choreographies/checkout/map").json()
            assert set(data["views"]["registered"]) == {"orders", "inventory", "payments"}
            mermaid = client.get("/api/v1/choreographies/checkout/map?format=mermaid&view=observed")
            assert mermaid.text.startswith("flowchart LR")
            assert client.get("/api/v1/choreographies/checkout/map?format=xml").status_code == 400
            assert (
                client.get(
                    "/api/v1/choreographies/none/map?format=mermaid&view=declared"
                ).status_code
                == 404
            )
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/choreographies/checkout/map").status_code == 503
