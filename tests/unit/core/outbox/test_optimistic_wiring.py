"""OUTBOX_OPTIMISTIC and OUTBOX_OPTIMISTIC_TIMEOUT_MS take effect where sagaz commits an
event: the outbox listener publishes it right after the insert (#943)."""

from __future__ import annotations

import pytest

from sagaz.core.config import SagaConfig
from sagaz.core.listeners import OutboxSagaListener
from sagaz.core.outbox import (
    InMemoryBroker,
    InMemoryOutboxStorage,
    OptimisticPublisher,
    OutboxConfig,
    OutboxStatus,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OUTBOX_OPTIMISTIC", raising=False)
    monkeypatch.delenv("OUTBOX_OPTIMISTIC_TIMEOUT_MS", raising=False)


def test_from_env_defaults_to_enabled_with_half_a_second() -> None:
    publisher = OptimisticPublisher.from_env(InMemoryOutboxStorage(), InMemoryBroker())
    assert (publisher.enabled, publisher.timeout_seconds) == (True, 0.5)


def test_from_env_reads_the_documented_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTBOX_OPTIMISTIC", "off")
    monkeypatch.setenv("OUTBOX_OPTIMISTIC_TIMEOUT_MS", "200")
    publisher = OptimisticPublisher.from_env(InMemoryOutboxStorage(), InMemoryBroker())
    assert (publisher.enabled, publisher.timeout_seconds) == (False, 0.2)


def test_from_env_names_an_unreadable_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTBOX_OPTIMISTIC", "perhaps")
    with pytest.raises(ValueError, match="OUTBOX_OPTIMISTIC"):
        OptimisticPublisher.from_env(InMemoryOutboxStorage(), InMemoryBroker())


def test_from_config_uses_the_outbox_config() -> None:
    config = OutboxConfig(optimistic_publish=False, optimistic_timeout_ms=50)
    publisher = OptimisticPublisher.from_config(InMemoryOutboxStorage(), InMemoryBroker(), config)
    assert (publisher.enabled, publisher.timeout_seconds) == (False, 0.05)


async def _emit(listener: OutboxSagaListener) -> None:
    await listener.on_saga_complete("orders", "saga-1", {})


async def test_listener_publishes_right_after_the_insert() -> None:
    storage, broker = InMemoryOutboxStorage(), InMemoryBroker()
    await broker.connect()
    listener = OutboxSagaListener(storage, publisher=OptimisticPublisher(storage, broker))
    await _emit(listener)
    [event] = await storage.get_events_by_saga("saga-1")
    assert event.status == OutboxStatus.SENT
    assert len(broker.get_messages("orders.completed")) == 1


async def test_listener_leaves_the_event_to_the_worker_when_disabled() -> None:
    storage, broker = InMemoryOutboxStorage(), InMemoryBroker()
    await broker.connect()
    publisher = OptimisticPublisher(storage, broker, enabled=False)
    await _emit(OutboxSagaListener(storage, publisher=publisher))
    [event] = await storage.get_events_by_saga("saga-1")
    assert event.status == OutboxStatus.PENDING
    assert broker.get_messages("orders.completed") == []


async def test_listener_skips_a_broker_this_process_did_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, broker = InMemoryOutboxStorage(), InMemoryBroker()  # never connected
    publisher = OptimisticPublisher(storage, broker)
    attempts: list[object] = []
    monkeypatch.setattr(publisher, "publish_after_commit", attempts.append)
    await _emit(OutboxSagaListener(storage, publisher=publisher))
    [event] = await storage.get_events_by_saga("saga-1")
    assert event.status == OutboxStatus.PENDING
    assert attempts == []


async def test_listener_without_publisher_only_inserts() -> None:
    storage = InMemoryOutboxStorage()
    await _emit(OutboxSagaListener(storage))
    [event] = await storage.get_events_by_saga("saga-1")
    assert event.status == OutboxStatus.PENDING


def _outbox_listener(config: SagaConfig) -> OutboxSagaListener:
    [listener] = [x for x in config.listeners if isinstance(x, OutboxSagaListener)]
    return listener


def test_saga_config_gives_its_outbox_listener_a_publisher_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OUTBOX_OPTIMISTIC_TIMEOUT_MS", "300")
    broker, outbox = InMemoryBroker(), InMemoryOutboxStorage()
    listener = _outbox_listener(SagaConfig(broker=broker, outbox_storage=outbox))
    assert listener.publisher is not None
    assert listener.publisher.broker is broker
    assert listener.publisher.storage is outbox
    assert (listener.publisher.enabled, listener.publisher.timeout_seconds) == (True, 0.3)


def test_saga_config_honours_outbox_optimistic_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OUTBOX_OPTIMISTIC", "false")
    config = SagaConfig(broker=InMemoryBroker(), outbox_storage=InMemoryOutboxStorage())
    listener = _outbox_listener(config)
    assert listener.publisher is not None
    assert listener.publisher.enabled is False
