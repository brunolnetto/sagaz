"""The registered view of a choreography: manifests in a shared registry (#751, #752)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import sagaz
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, EventBus, on_event
from sagaz.choreography.protocol import Choreography, Role
from sagaz.choreography.registry import (
    InMemoryManifestRegistry,
    Manifest,
    StorageManifestRegistry,
)
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.tenant import tenant_scope

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def manifest(**changes: Any) -> Manifest:
    fields: dict[str, Any] = {
        "choreography": "checkout",
        "participant": "inventory",
        "service": "stock",
        "instance": "i-1",
        "handles": {"order.created": frozenset({"stock.reserved"}), "audit.asked": None},
        "compensates": frozenset({"order.created"}),
        "joins": frozenset({frozenset({"a", "b"})}),
        "sagaz_version": "2.12.0",
        "definition_version": "1.0.0",
        "definition_digest": "sha256:abc",
        "started_at": T0,
        "heartbeat_at": T0,
        "ttl": 90.0,
    }
    return Manifest(**{**fields, **changes})


class TestManifest:
    def test_it_round_trips(self):
        m = manifest()
        assert Manifest.from_dict(m.to_dict()) == m
        assert m.to_dict()["handles"] == {"audit.asked": None, "order.created": ["stock.reserved"]}

    def test_its_key_and_freshness(self):
        m = manifest()
        assert m.key == ("checkout", "inventory", "stock", "i-1")
        assert m.expires_at == T0 + timedelta(seconds=90)
        assert m.live(T0 + timedelta(seconds=89))
        assert not m.live(T0 + timedelta(seconds=90))
        assert m.age(T0 + timedelta(seconds=5)) == 5
        assert m.beat(T0 + timedelta(seconds=60)).live(T0 + timedelta(seconds=120))

    @pytest.mark.parametrize("field", ["choreography", "participant", "service", "instance"])
    def test_its_identity_is_checked(self, field):
        with pytest.raises(SagaDefinitionError, match=field):
            manifest(**{field: ""})
        with pytest.raises(SagaDefinitionError, match="':'"):
            manifest(**{field: "a:b"})

    def test_a_newer_layout_is_refused(self):
        with pytest.raises(SagaDefinitionError, match="schema"):
            Manifest.from_dict({**manifest().to_dict(), "schema": 2})


class TestSettings:
    def test_ttl_must_exceed_the_heartbeat(self):
        with pytest.raises(SagaDefinitionError, match="must exceed"):
            InMemoryManifestRegistry(heartbeat=30, ttl=30)


@pytest.fixture(params=["memory", "storage", "sqlite"])
async def registry(request, tmp_path):
    clock = Clock()
    if request.param == "memory":
        yield InMemoryManifestRegistry(clock=clock)
    elif request.param == "storage":
        yield StorageManifestRegistry(InMemorySagaStorage(), clock=clock)
    else:
        storage = SQLiteSagaStorage(str(tmp_path / "sagas.db"))
        async with storage:
            yield StorageManifestRegistry(storage, clock=clock)


class TestRegistry:
    async def test_publish_replace_and_withdraw(self, registry):
        await registry.publish(manifest())
        await registry.publish(manifest(instance="i-2"))
        await registry.publish(manifest(sagaz_version="2.12.1"))
        await registry.publish(manifest(choreography="returns"))
        found = await registry.manifests("checkout")
        assert [m.instance for m in found] == ["i-1", "i-2"]
        assert found[0].sagaz_version == "2.12.1"
        await registry.withdraw(found[0].key)
        await registry.withdraw(found[0].key)  # twice: nothing
        assert [m.instance for m in await registry.manifests("checkout")] == ["i-2"]

    async def test_an_expired_manifest_leaves_the_map_and_is_pruned(self, registry):
        await registry.publish(manifest())
        await registry.publish(manifest(instance="i-2", heartbeat_at=T0 + timedelta(seconds=60)))
        registry.clock.now = T0 + timedelta(seconds=100)
        assert [m.instance for m in await registry.manifests("checkout")] == ["i-2"]
        everything = await registry.manifests("checkout", include_expired=True)
        assert len(everything) == 2
        assert await registry.prune("checkout") == 1
        assert len(await registry.manifests("checkout", include_expired=True)) == 1

    async def test_it_is_shared_whatever_the_tenant_in_scope(self, registry):
        with tenant_scope("acme"):
            await registry.publish(manifest())
        with tenant_scope("globex"):
            assert len(await registry.manifests("checkout")) == 1


# ----------------------------------------------------------------------
# Engines publishing their participants
# ----------------------------------------------------------------------

CHECKOUT = Choreography(
    "checkout",
    version="1.2.0",
    roles={
        "orders": Role(emits={"order.created"}, handles={"stock.reserved": {"order.done"}}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
    },
    completion_events={"order.done"},
)


def inventory() -> ChoreographedSaga:
    saga = ChoreographedSaga(name="inventory")
    return saga.on("order.created", lambda e, s: None, lambda e, s: None)


def orders() -> ChoreographedSaga:
    return ChoreographedSaga(name="orders").on("stock.reserved", lambda e, s: None)


def engine(
    registry, service: str, *participants: ChoreographedSaga, **kw: Any
) -> ChoreographyEngine:
    built = ChoreographyEngine(
        EventBus(),
        choreography=kw.pop("choreography", CHECKOUT),
        service=service,
        registry=registry,
        **kw,
    )
    for participant in participants:
        built.register(participant)
    return built


class TestEngine:
    def test_it_needs_a_choreography_and_a_service(self):
        registry = InMemoryManifestRegistry()
        with pytest.raises(SagaDefinitionError, match="choreography="):
            ChoreographyEngine(EventBus(), registry=registry, service="stock")
        with pytest.raises(SagaDefinitionError, match="service="):
            ChoreographyEngine(EventBus(), registry=registry, choreography=CHECKOUT)

    async def test_start_publishes_and_stop_withdraws(self):
        registry = InMemoryManifestRegistry(clock=Clock())
        stock = engine(registry, "stock", inventory(), instance="i-1")
        await stock.start()
        (published,) = await registry.manifests("checkout")
        assert published.key == ("checkout", "inventory", "stock", "i-1")
        assert published.handles == {"order.created": frozenset({"stock.reserved"})}
        assert published.compensates == frozenset({"order.created"})
        assert (published.definition_version, published.definition_digest) == (
            "1.2.0",
            CHECKOUT.digest,
        )
        assert published.sagaz_version == sagaz.__version__
        assert published.ttl == registry.ttl
        await stock.stop()
        assert await registry.manifests("checkout") == []

    async def test_services_on_one_storage_share_the_map(self):
        registry = StorageManifestRegistry(InMemorySagaStorage())
        stock, shop = engine(registry, "stock", inventory()), engine(registry, "shop", orders())
        await stock.start()
        await shop.start()
        found = await registry.manifests("checkout")
        assert {(m.participant, m.service) for m in found} == {
            ("inventory", "stock"),
            ("orders", "shop"),
        }
        assert next(m for m in found if m.participant == "orders").emits == frozenset(
            {"order.created"}
        )
        await stock.stop()
        await shop.stop()

    async def test_the_heartbeat_refreshes_adds_and_withdraws(self):
        clock = Clock()
        registry = InMemoryManifestRegistry(heartbeat=0.01, ttl=1, clock=clock)
        stock = engine(registry, "stock", inventory(), instance="i-1")
        await stock.start()
        clock.now = T0 + timedelta(seconds=30)
        extra = orders()
        stock.register(extra)
        await asyncio.sleep(0.05)
        found = await registry.manifests("checkout")
        assert {m.participant for m in found} == {"inventory", "orders"}
        refreshed = next(m for m in found if m.participant == "inventory")
        assert (refreshed.started_at, refreshed.heartbeat_at) == (T0, clock.now)
        stock.unregister(extra.saga_id)
        await asyncio.sleep(0.05)
        assert [m.participant for m in await registry.manifests("checkout")] == ["inventory"]
        await stock.stop()

    async def test_a_dead_instance_expires_and_a_rolling_deploy_lists_both_versions(self):
        clock = Clock()
        registry = InMemoryManifestRegistry(heartbeat=30, ttl=90, clock=clock)
        old = engine(registry, "stock", inventory(), instance="old")
        await old.start()
        newer = Choreography.from_dict({**CHECKOUT.to_dict(), "version": "1.3.0"})
        new = engine(registry, "stock", inventory(), instance="new", choreography=newer)
        await new.start()
        versions = {m.instance: m.definition_version for m in await registry.manifests("checkout")}
        assert versions == {"old": "1.2.0", "new": "1.3.0"}
        old.manifests._task.cancel()  # the old instance dies without stopping
        await new.manifests.refresh()  # the new one keeps beating
        clock.now = T0 + timedelta(seconds=91)
        await new.manifests.refresh()
        assert [m.instance for m in await registry.manifests("checkout")] == ["new"]
        await new.stop()

    async def test_a_failed_refresh_is_logged_and_retried(self, caplog):
        registry = InMemoryManifestRegistry(heartbeat=0.01, ttl=1, clock=Clock())
        stock = engine(registry, "stock", inventory())
        await stock.start()
        calls = 0
        publish = registry.publish

        async def flaky(m: Manifest) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                msg = "storage down"
                raise ConnectionError(msg)
            await publish(m)

        registry.publish = flaky  # type: ignore[method-assign]
        await asyncio.sleep(0.06)
        assert calls >= 2
        assert "could not refresh" in caplog.text
        await stock.stop()

    async def test_without_a_registry_nothing_is_published(self):
        plain = ChoreographyEngine(EventBus(), choreography=CHECKOUT, service="stock")
        plain.register(inventory())
        await plain.start()
        assert plain.manifests.published == []
        await plain.stop()
