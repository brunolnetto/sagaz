"""The map is observation: a registry that fails never fails an engine or a tracker (#751, #753)."""

from __future__ import annotations

import asyncio

import pytest

from sagaz.choreography import EventBus
from sagaz.choreography._manifests import Observing
from sagaz.choreography._observed import EdgeRecorder
from sagaz.choreography.registry import InMemoryManifestRegistry
from tests.unit.test_choreography_registry import CHECKOUT, Clock, engine, inventory


class _DownError(Exception):
    pass


async def _fail(*_args: object) -> None:
    msg = "registry down"
    raise _DownError(msg)


class TestEngineManifests:
    async def test_a_failed_withdraw_is_logged_and_the_stop_goes_on(self, caplog):
        registry = InMemoryManifestRegistry(clock=Clock())
        stock = engine(registry, "stock", inventory(), instance="i-1")
        await stock.start()
        registry.withdraw = _fail  # type: ignore[method-assign]

        await stock.stop()

        assert "could not withdraw the manifest" in caplog.text
        assert stock.manifests.published == []

    async def test_refresh_without_a_registry_does_nothing(self):
        from sagaz.choreography import ChoreographyEngine

        plain = ChoreographyEngine(EventBus(), choreography=CHECKOUT, service="stock")
        plain.register(inventory())
        await plain.manifests.refresh()
        assert plain.manifests.published == []


class TestObserving:
    def observing(self, registry: InMemoryManifestRegistry | None) -> Observing:
        return Observing(registry, CHECKOUT, "t-1", EdgeRecorder())

    async def test_without_a_registry_nothing_is_published(self):
        observing = self.observing(None)
        await observing.start()
        await observing.publish()
        await observing.stop()

    async def test_a_failed_publish_on_stop_is_logged(self, caplog):
        registry = InMemoryManifestRegistry(clock=Clock())
        observing = self.observing(registry)
        await observing.start()
        registry.publish_observation = _fail  # type: ignore[method-assign]

        await observing.stop()

        assert "could not publish the observed edges" in caplog.text

    async def test_a_failed_beat_is_logged_and_retried(self, caplog):
        registry = InMemoryManifestRegistry(heartbeat=0.01, ttl=1, clock=Clock())
        calls = 0
        publish = registry.publish_observation

        async def flaky(observation) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                await _fail()
            await publish(observation)

        registry.publish_observation = flaky  # type: ignore[method-assign]
        observing = self.observing(registry)
        await observing.start()
        await asyncio.sleep(0.06)
        await observing.stop()

        assert calls >= 2
        assert "could not publish the observed edges" in caplog.text
        assert await registry.stored_observations("checkout")


@pytest.fixture(autouse=True)
def _quiet(caplog):
    caplog.set_level("ERROR")


class TestDriftWithoutADefinition:
    """With no declared choreography, observed edges are checked against the registry."""

    def findings(self):
        from sagaz.choreography._map_drift import drift
        from sagaz.choreography._observed import ObservedEdge
        from sagaz.choreography.map import registered_view
        from tests.unit.test_choreography_registry import T0, manifest

        unversioned = manifest(
            handles={"order.created": frozenset({"stock.reserved"})},
            definition_version=None,
            definition_digest=None,
        )
        view = registered_view([unversioned], frozenset())
        edges = [
            ObservedEdge("inventory", "order.created", "stock.reserved", 3, T0),
            ObservedEdge("inventory", "audit.asked", "audit.done", 1, T0),
            ObservedEdge("ghost", None, "boo", 1, T0),
        ]
        return drift(None, view, edges)

    def test_only_what_the_registry_does_not_allow_is_reported(self):
        assert [(f.kind, f.participant, f.events) for f in self.findings()] == [
            ("undeclared_edge", "inventory", ("audit.asked", "audit.done")),
            ("unregistered_edge", "ghost", ("boo",)),
        ]

    def test_a_finding_reads_and_serializes(self):
        finding = self.findings()[0]
        assert str(finding).startswith("[undeclared_edge] 'inventory' was seen emitting")
        assert finding.to_dict()["events"] == ["audit.asked", "audit.done"]
