"""Signed choreography events: envelope, keys, transports, verification (#724-#727)."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime

import pytest

pytest.importorskip("cryptography")

from sagaz.choreography import (
    COMPENSATE,
    ChoreographedSaga,
    ChoreographyEngine,
    Event,
    EventBus,
    compensate,
    on_event,
)
from sagaz.choreography.buses.redis_streams import _event_to_fields, _fields_to_event
from sagaz.choreography.protocol import Choreography, Role
from sagaz.choreography.registry import InMemoryManifestRegistry
from sagaz.choreography.signing import (
    CONTROL_EVENTS,
    KeyRing,
    ParticipantKey,
    Signing,
    canonical_bytes,
)
from sagaz.core.exceptions import SagaDefinitionError

INVENTORY = ParticipantKey.generate("inventory", "inv-1")
ORDERS = ParticipantKey.generate("orders", "ord-1")


def event(**changes) -> Event:
    fields = {
        "event_type": "stock.reserved",
        "data": {"sku": "a", "qty": 2},
        "saga_id": "o-1",
        "source": "inventory",
        "causation_id": "c-1",
        "lineage": (("c-1", "inventory"),),
        "created_at": datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
        "event_id": "e-1",
    }
    return Event(**{**fields, **changes})


class TestEnvelope:
    def test_what_is_signed(self):
        signed = canonical_bytes(event())
        assert signed.startswith(b"sagaz-choreography-event-signature-v1\n")
        assert b'"lineage":[["c-1","inventory"]]' in signed
        assert b"trace_context" not in signed
        assert b"recorded_at" not in signed
        assert canonical_bytes(event(trace_context={"traceparent": "x"})) == signed
        assert canonical_bytes(event(data={"qty": 2, "sku": "a"})) == signed  # key order

    def test_the_signature_travels_only_when_set(self):
        assert "signature" not in event().to_dict()
        signed = INVENTORY.sign(event())
        assert set(signed.signature) == {"v", "alg", "key", "sig"}
        assert Event.from_dict(signed.to_dict()) == signed

    def test_a_derived_event_does_not_copy_a_signature(self):
        signed = INVENTORY.sign(event())
        assert Event("next", source="orders").caused_by(signed).signature is None
        assert signed.with_saga("o-2").signature is None


ring = KeyRing([INVENTORY.public, ORDERS.public])


class TestVerification:
    def test_a_signed_event_verifies_through_a_round_trip(self):
        signed = INVENTORY.sign(event())
        assert ring.check(signed) is None
        assert ring.check(Event.from_dict(signed.to_dict())) is None
        assert ring.check(replace(signed, trace_context={"traceparent": "y"})) is None

    @pytest.mark.parametrize(
        ("tamper", "reason"),
        [
            (lambda e: replace(e, data={"sku": "a", "qty": 200}), "bad_signature"),
            (lambda e: replace(e, lineage=()), "bad_signature"),
            (lambda e: replace(e, event_type=COMPENSATE), "bad_signature"),
            (lambda e: replace(e, signature=None), "unsigned"),
            (lambda e: replace(e, signature={**e.signature, "v": "9"}), "malformed"),
            (lambda e: replace(e, signature={**e.signature, "key": "nobody"}), "unknown_key"),
            (lambda e: replace(e, signature={**e.signature, "sig": "!!"}), "bad_signature"),
            (lambda e: replace(e, source="orders"), "wrong_signer"),
        ],
    )
    def test_what_fails(self, tamper, reason):
        assert ring.check(tamper(INVENTORY.sign(event()))) == reason

    def test_another_participant_cannot_sign_in_a_name(self):
        forged = ORDERS.sign(event(source="inventory"))  # orders signs as inventory
        assert ring.check(forged) == "wrong_signer"

    def test_rotation_overlaps_and_revocation_refuses(self):
        new = ParticipantKey.generate("inventory", "inv-2")
        rotating = KeyRing([INVENTORY.public, new.public])
        assert rotating.check(INVENTORY.sign(event())) is None
        assert rotating.check(new.sign(event())) is None
        assert len(rotating.keys_of("inventory")) == 2
        rotating.revoke("inv-1")
        assert rotating.check(INVENTORY.sign(event())) == "revoked_key"
        rotating.add(INVENTORY.public)  # trusting it again does not undo the revocation
        assert rotating.check(INVENTORY.sign(event())) == "revoked_key"
        assert [k.key_id for k in rotating.keys_of("inventory")] == ["inv-2"]
        rotating.revoke("never-seen")
        assert rotating.check(replace(new.sign(event()), signature=None)) == "unsigned"

    def test_a_key_id_names_one_participant(self):
        with pytest.raises(SagaDefinitionError, match="is 'inventory'"):
            KeyRing([INVENTORY.public, replace(ORDERS.public, key_id="inv-1")])

    def test_a_key_from_its_private_bytes(self):
        from cryptography.hazmat.primitives import serialization

        raw = INVENTORY.private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        same = ParticipantKey.from_private_bytes("inventory", "inv-1", raw)
        assert ring.check(same.sign(event())) is None


class TestTransports:
    def test_redis_streams(self):
        signed = INVENTORY.sign(event())
        fields = {k.encode(): v.encode() for k, v in _event_to_fields(signed).items()}
        assert ring.check(_fields_to_event(fields)) is None
        unsigned = {k.encode(): v.encode() for k, v in _event_to_fields(event()).items()}
        assert b"signature" not in unsigned

    @pytest.mark.parametrize("fmt", ["avro", "json"])
    async def test_the_schema_registry(self, fmt):
        pytest.importorskip("confluent_kafka")
        pytest.importorskip("fastavro")
        from confluent_kafka.schema_registry._async.mock_schema_registry_client import (
            AsyncMockSchemaRegistryClient,
        )

        from sagaz.integrations.schema_registry import SchemaRegistrySerializer

        schema = (
            {
                "type": "record",
                "name": "Stock",
                "fields": [{"name": "sku", "type": "string"}, {"name": "qty", "type": "long"}],
            }
            if fmt == "avro"
            else {"type": "object"}
        )
        serializer = SchemaRegistrySerializer(
            AsyncMockSchemaRegistryClient({"url": "mock://registry"}),
            {"stock.reserved": schema},
            format=fmt,
            envelope="choreography",
        )
        signed = INVENTORY.sign(event())
        value = await serializer.serialize("t", signed.to_dict(), signed.event_type)
        read = Event.from_dict(await serializer.deserialize("t", value))
        assert ring.check(read) is None


class TestSettings:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"verify": "maybe"}, "verify must be"),
            ({"scope": "some"}, "scope must be"),
            ({"keys": [INVENTORY, ParticipantKey.generate("inventory")]}, "two signing keys"),
        ],
    )
    def test_they_are_checked(self, kwargs, message):
        with pytest.raises(SagaDefinitionError, match=message):
            Signing(**kwargs)

    def test_the_default_ring_trusts_its_own_keys(self):
        signing = Signing(keys=[INVENTORY])
        assert signing.ring.check(INVENTORY.sign(event())) is None
        assert signing.public_keys("inventory") == {"inv-1": INVENTORY.public.public}
        assert signing.public_keys("orders") == {}
        assert signing.sign(event(source="orders")).signature is None


# ----------------------------------------------------------------------
# Engines that sign and verify
# ----------------------------------------------------------------------


class Inventory(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="inventory")
        self.released: list[str] = []
        self.reserved: list[str] = []

    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        self.reserved.append(event.saga_id)
        await self.emit("stock.reserved", {})

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        self.released.append(event.saga_id)


class Orders(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="orders")

    @on_event("stock.reserved")
    async def confirm(self, event: Event) -> None:
        await self.emit("order.completed", {})


def shop(verify: str, scope: str = "control"):
    bus = EventBus()
    trust = KeyRing([INVENTORY.public, ORDERS.public])
    stock = ChoreographyEngine(
        bus,
        signing=Signing([INVENTORY], trust, verify, scope),
        completion_events={"order.completed"},
    )
    shop_engine = ChoreographyEngine(
        bus, signing=Signing([ORDERS], trust, verify, scope), completion_events={"order.completed"}
    )
    inventory, orders = Inventory(), Orders()
    stock.register(inventory)
    shop_engine.register(orders)
    return bus, (stock, shop_engine), inventory, orders


pytestmark = pytest.mark.filterwarnings("ignore:.*completion_events.*:DeprecationWarning")


class TestEngines:
    async def test_what_participants_publish_is_signed_and_verifies(self):
        bus, engines, inventory, orders = shop("enforce", "all")
        for engine in engines:
            await engine.start()
        await orders.begin("order.created", {})
        assert inventory.reserved
        published = [e for e in bus.published if e.source]
        assert published
        assert all(ring.check(e) is None for e in published)
        assert bus.published[-1].event_type == "order.completed"
        for engine in engines:
            await engine.stop()

    @staticmethod
    async def stock_only(verify: str) -> tuple[EventBus, ChoreographyEngine, Inventory, Event]:
        """Inventory alone, holding a reservation for o-1 that nothing completes."""
        bus = EventBus()
        trust = KeyRing([INVENTORY.public, ORDERS.public])
        engine = ChoreographyEngine(
            bus, signing=Signing([INVENTORY], trust, verify), completion_events={"order.completed"}
        )
        inventory = Inventory()
        engine.register(inventory)
        await engine.start()
        first = ORDERS.sign(Event("order.created", {}, saga_id="o-1", source="orders"))
        await bus.publish(first)
        assert inventory.reserved == ["o-1"]
        return bus, engine, inventory, first

    async def test_enforce_refuses_a_forged_compensation_and_takes_a_signed_one(self, caplog):
        bus, engine, inventory, first = await self.stock_only("enforce")
        forged = Event(COMPENSATE, {"reason": "forged"}, saga_id="o-1", source="orders")
        await bus.publish(forged)
        await bus.publish(
            INVENTORY.sign(replace(forged, event_id="x"))
        )  # inventory's key, orders' name
        assert inventory.released == []
        assert "refuses 'choreography.compensate'" in caplog.text
        await bus.publish(ORDERS.sign(replace(forged, event_id="y")))
        assert inventory.released == ["o-1"]
        await engine.stop()

    async def test_report_handles_it_and_says_so(self, caplog):
        bus, engine, inventory, _ = await self.stock_only("report")
        with caplog.at_level(logging.WARNING):
            await bus.publish(Event(COMPENSATE, {"reason": "forged"}, saga_id="o-1"))
        assert inventory.released == ["o-1"]
        assert "would refuse" in caplog.text
        assert "unsigned" in caplog.text
        await engine.stop()

    async def test_scope_control_lets_business_events_through_and_all_does_not(self):
        bus, engines, inventory, _ = shop("enforce", "control")
        await engines[0].start()
        await bus.publish(Event("order.created", {}, saga_id="o-2", source="orders"))
        assert inventory.reserved == ["o-2"]
        await engines[0].stop()
        bus, engines, inventory, _ = shop("enforce", "all")
        await engines[0].start()
        await bus.publish(Event("order.created", {}, saga_id="o-3", source="orders"))
        assert inventory.reserved == []
        await engines[0].stop()

    async def test_a_failure_compensates_with_signed_control_events(self):
        class Broken(Orders):
            @on_event("stock.reserved", max_retries=0)
            async def confirm(self, event: Event) -> None:
                msg = "no"
                raise RuntimeError(msg)

        bus = EventBus()
        trust = KeyRing([INVENTORY.public, ORDERS.public])
        stock = ChoreographyEngine(
            bus,
            signing=Signing([INVENTORY], trust, "enforce"),
            completion_events={"order.completed"},
        )
        shop_engine = ChoreographyEngine(
            bus, signing=Signing([ORDERS], trust, "enforce"), completion_events={"order.completed"}
        )
        inventory, orders = Inventory(), Broken()
        stock.register(inventory)
        shop_engine.register(orders)
        await stock.start()
        await shop_engine.start()
        await orders.begin("order.created", {}, correlation_id="o-4")
        assert inventory.released == ["o-4"]
        controls = [e for e in bus.published if e.event_type in CONTROL_EVENTS]
        assert controls
        assert all(ring.check(e) is None for e in controls)
        await stock.stop()
        await shop_engine.stop()

    async def test_manifests_publish_the_public_keys_and_a_ring_reads_them(self):
        checkout = Choreography(
            "checkout",
            roles={
                "orders": Role(
                    emits={"order.created"}, handles={"stock.reserved": {"order.completed"}}
                ),
                "inventory": Role(
                    handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
                ),
            },
            completion_events={"order.completed"},
        )
        registry = InMemoryManifestRegistry()
        engine = ChoreographyEngine(
            EventBus(),
            choreography=checkout,
            service="stock",
            registry=registry,
            signing=Signing([INVENTORY]),
        )
        engine.register(Inventory())
        await engine.start()
        (manifest,) = await registry.manifests("checkout")
        assert manifest.keys == {"inv-1": INVENTORY.public.public}
        from_map = KeyRing.from_manifests(await registry.manifests("checkout"))
        assert from_map.check(INVENTORY.sign(event())) is None
        await engine.stop()

    async def test_the_outbox_relay_and_a_deadline_sign_too(self):
        from datetime import timedelta

        from sagaz.core.storage.saga_log import InMemorySagaLogStore

        bus = EventBus()
        engine = ChoreographyEngine(
            bus,
            saga_log=InMemorySagaLogStore(),
            signing=Signing([ORDERS], verify="enforce", scope="all"),
            completion_events={"order.completed"},
        )
        orders = Orders()
        engine.register(orders)
        await engine.start()
        await orders.begin("order.created", {}, correlation_id="o-5", deadline=timedelta(seconds=1))
        await engine.relay.relay()
        expired = datetime.now(UTC) + timedelta(seconds=5)
        assert await engine.deadlines.expire(expired) == 1
        await engine.relay.relay()
        types = [e.event_type for e in bus.published]
        assert "order.created" in types
        assert COMPENSATE in types
        assert all(ring.check(e) is None for e in bus.published if e.source == "orders")
        await engine.stop()


class TestSigningBus:
    async def test_it_delegates_everything_but_publishing(self):
        from sagaz.choreography._signing_bus import SigningBus

        inner = EventBus()
        bus = SigningBus(inner, Signing([INVENTORY]))
        await bus.start()
        await bus.publish(event())
        assert bus.published == inner.published
        assert inner.published[0].signature is not None
        bus.clear_history()
        assert inner.published == []
        await bus.stop()
