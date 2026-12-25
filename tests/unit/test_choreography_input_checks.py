"""A choreography refuses invalid input where it is written (#731).

Participant declarations raise ``SagaDefinitionError`` (a ``ValueError``), as the
duplicate-participant check does. Engine, tracker, state and bus options raise
``ValueError``; an event's payload of the wrong type raises ``TypeError``. Each message
names the parameter and the value. Valid uses, boundaries included, keep working.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    Event,
    EventBus,
    compensate,
    on_event,
)
from sagaz.choreography._dispatch import RetryDefaults
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig
from sagaz.choreography.state.memory import InMemoryParticipantState
from sagaz.choreography.tracker import ChoreographyTracker
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.tenant import InvalidTenantIdError
from tests.unit._blueprint import ending


async def handler(event, me):
    return None


# ------------------------------------------------------------------------ participants


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"name": ""}, "name must be a non-empty string, not ''"),
        ({"name": 42}, "name must be a non-empty string, not 42"),
        ({"name": "p", "formerly": "old"}, "formerly must be a list of strings"),
        ({"name": "p", "formerly": [""]}, "each of formerly must be a non-empty string"),
    ],
)
def test_a_participant_name_is_checked(options, message):
    with pytest.raises(SagaDefinitionError, match=message):
        ChoreographedSaga(**options)


def test_a_participant_keeps_its_default_name_and_former_names():
    assert ChoreographedSaga().name == "ChoreographedSaga"
    saga = ChoreographedSaga(name="stock", formerly=["inventory", "warehouse"])
    assert (saga.name, saga.formerly) == ("stock", ("inventory", "warehouse"))


@pytest.mark.parametrize(
    ("arguments", "options", "message"),
    [
        (("", handler), {}, "event_type must be a non-empty string, not ''"),
        ((None, handler), {}, "event_type must be a non-empty string, not None"),
        (("x", "nope"), {}, "handler of 'x': handler must be callable, not 'nope'"),
        (("x", handler, "nope"), {}, "handler of 'x': compensation must be callable"),
        (("x", handler), {"emits": "stock.reserved"}, r"write \['stock.reserved'\]"),
        (("x", handler), {"emits": [""]}, "each of handler of 'x': emits"),
        (("x", handler), {"max_retries": -1}, "max_retries must be an integer >= 0, not -1"),
        (("x", handler), {"max_retries": True}, "max_retries must be an integer >= 0"),
        (("x", handler), {"max_retries": 1.5}, "max_retries must be an integer >= 0"),
        (("x", handler), {"timeout_seconds": 0}, "timeout_seconds must be a number > 0, not 0"),
        (("x", handler), {"timeout_seconds": -1}, "timeout_seconds must be a number > 0"),
    ],
)
def test_on_refuses_an_invalid_declaration(arguments, options, message):
    participant = ChoreographedSaga(name="p")
    with pytest.raises(SagaDefinitionError, match=message):
        participant.on(*arguments, **options)
    assert not participant.handles("x")  # nothing half-registered


def test_on_accepts_valid_declarations():
    participant = ChoreographedSaga(name="p").on(
        "x",
        handler,
        handler,
        max_retries=0,
        timeout_seconds=0.5,
        emits=("a", "b"),
    )
    participant.on("y", lambda event, me: None, emits=[])
    assert participant.emits("x") == frozenset({"a", "b"})
    assert participant.emits("y") == frozenset()
    assert participant.retry_policy("x") == (0, 0.5)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"event_type": ""}, "event_type must be a non-empty string"),
        ({"event_type": "x", "emits": "y"}, r"write \['y'\]"),
        ({"event_type": "x", "max_retries": -1}, "max_retries must be an integer >= 0"),
        ({"event_type": "x", "timeout_seconds": 0}, "timeout_seconds must be a number > 0"),
    ],
)
def test_on_event_refuses_an_invalid_declaration_when_it_decorates(options, message):
    with pytest.raises(SagaDefinitionError, match=message):
        on_event(**options)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"event_type": ""}, "event_type must be a non-empty string"),
        ({"event_type": "x", "max_retries": -2}, "max_retries must be an integer >= 0"),
        ({"event_type": "x", "timeout_seconds": -1}, "timeout_seconds must be a number > 0"),
    ],
)
def test_compensate_refuses_an_invalid_declaration(options, message):
    with pytest.raises(SagaDefinitionError, match=message):
        compensate(**options)


def test_declarative_handlers_keep_working():
    class Stock(ChoreographedSaga):
        @on_event("order.created", max_retries=0, timeout_seconds=1, emits=["stock.reserved"])
        async def reserve(self, event):
            return None

        @compensate("order.created", max_retries=0)
        async def release(self, event):
            return None

    stock = Stock()
    assert stock.emits("order.created") == frozenset({"stock.reserved"})
    assert stock.retry_policy("order.created") == (0, 1)


# ------------------------------------------------------------------------------ events


@pytest.mark.parametrize(
    ("arguments", "options", "error", "message"),
    [
        (("",), {}, ValueError, "event_type must be a non-empty string, not ''"),
        ((None,), {}, ValueError, "event_type must be a non-empty string, not None"),
        (("x",), {"data": "nope"}, TypeError, "data must be a dict, not str 'nope'"),
        (("x",), {"data": None}, TypeError, "data must be a dict, not NoneType None"),
        (("x",), {"tenant_id": "Not Valid!"}, InvalidTenantIdError, "'Not Valid!'"),
        (("x",), {"tenant_id": ""}, InvalidTenantIdError, "Invalid tenant id ''"),
    ],
)
def test_an_event_is_checked_when_it_is_made(arguments, options, error, message):
    with pytest.raises(error, match=message):
        Event(*arguments, **options)


def test_valid_events_keep_working_and_survive_the_wire():
    event = Event("order.created", {"id": 1}, tenant_id="acme-1.eu_west", saga_id="s")
    assert Event.from_dict(event.to_dict()) == event
    assert Event("x").tenant_id == "default"
    assert Event.from_dict({**Event("x").to_dict(), "data": None}).data == {}


async def test_begin_refuses_an_invalid_deadline_before_claiming_anything():
    engine = ChoreographyEngine(EventBus())
    orders = ChoreographedSaga(name="orders")
    engine.register(orders)
    await engine.start()
    try:
        for deadline in (-5, 0, timedelta(seconds=-1), "soon", True):
            with pytest.raises(ValueError, match="deadline must be a positive number"):
                await orders.begin("order.created", correlation_id="c-1", deadline=deadline)
        # The refused attempts did not claim the correlation id.
        event = await orders.begin("order.created", correlation_id="c-1", deadline=0.5)
        assert event.saga_id == "c-1"
        await orders.begin("order.created", deadline=timedelta(minutes=1))
    finally:
        await engine.stop()


async def test_begin_and_emit_refuse_an_empty_event_type():
    engine = ChoreographyEngine(EventBus())
    orders = ChoreographedSaga(name="orders")
    engine.register(orders)
    with pytest.raises(ValueError, match="event_type must be a non-empty string"):
        await orders.begin("")
    with pytest.raises(ValueError, match="event_type must be a non-empty string"):
        await orders.emit("")


# ---------------------------------------------------------------------- engine options


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"deadline_poll_interval": 0}, "deadline_poll_interval must be a number > 0, not 0"),
        ({"deadline_poll_interval": -1}, "deadline_poll_interval must be a number > 0"),
        ({"deadline_lease": -1}, "deadline_lease must be a number > 0, not -1"),
        ({"relay_interval": 0}, "relay_interval must be a number > 0, not 0"),
        ({"default_max_retries": -1}, "default_max_retries must be an integer >= 0, not -1"),
        ({"default_max_retries": True}, "default_max_retries must be an integer >= 0"),
        ({"default_timeout": 0}, "default_timeout must be a number > 0, not 0"),
        ({"default_timeout": -1}, "default_timeout must be a number > 0, not -1"),
        ({"delivery_lease": 0}, "delivery_lease must be a number > 0, not 0"),
        ({"delivery_lease": -1}, "delivery_lease must be a number > 0, not -1"),
        ({"retry_backoff_base": -1}, "retry_backoff_base must be a number >= 0, not -1"),
        ({"retry_backoff_base": "x"}, "retry_backoff_base must be a number >= 0, not 'x'"),
        ({"listener_timeout": 0}, "listener_timeout must be a number > 0, not 0"),
        ({"listener_timeout": -1}, "listener_timeout must be a number > 0, not -1"),
    ],
)
def test_the_engine_refuses_invalid_options(options, message):
    with pytest.raises(ValueError, match=message):
        ChoreographyEngine(EventBus(), **options)


def test_the_engine_accepts_valid_options_and_boundaries():
    engine = ChoreographyEngine(
        EventBus(),
        deadline_poll_interval=0.01,
        deadline_lease=1,
        relay_interval=0.05,
        default_max_retries=0,
        default_timeout=None,
        delivery_lease=None,
        retry_backoff_base=0,
        listener_timeout=None,
    )
    assert engine._completion_events == frozenset()  # they come from a choreography
    ChoreographyEngine(EventBus(), delivery_lease=30)
    ChoreographyEngine(EventBus())


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("max_retries", -1, "default_max_retries must be an integer >= 0"),
        ("max_retries", "x", "default_max_retries must be an integer >= 0"),
        ("timeout_seconds", True, "default_timeout must be a number > 0"),
        ("retry_backoff_base", -1, "retry_backoff_base must be a number >= 0"),
        ("delivery_lease", "x", "delivery_lease must be a number > 0"),
    ],
)
def test_retry_defaults_refuse_invalid_values(field, value, message):
    with pytest.raises(ValueError, match=message):
        RetryDefaults(**{field: value})


# --------------------------------------------------------------------- tracker options


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"listener_timeout": -1}, "listener_timeout must be a number > 0, not -1"),
        ({"stall_after": -10}, "stall_after must be a number >= 0, not -10"),
        ({"stall_after": timedelta(seconds=-1)}, "stall_after must be a number >= 0"),
        ({"stall_after": "soon"}, "stall_after must be a number >= 0, not 'soon'"),
    ],
)
def test_the_tracker_refuses_invalid_options(options, message):
    with pytest.raises(ValueError, match=message):
        ChoreographyTracker(EventBus(), **options)


def test_a_storage_names_the_saga_log_and_the_migration_guide():
    """3.0 removed the tracker's saga records (#700): by keyword or in second place (2.x)."""
    from sagaz.choreography import PartitionedTrackers
    from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage

    storage = InMemorySagaStorage()
    expected = r"removed in 3\.0.*saga_log=.*migrating-to-3\.0\.md"
    for build in (
        lambda: ChoreographyTracker(EventBus(), storage=storage),
        lambda: ChoreographyTracker(EventBus(), storage),
        lambda: PartitionedTrackers(EventBus(), 2, storage=storage),
    ):
        with pytest.raises(ValueError, match=expected):
            build()


def test_the_tracker_accepts_valid_options_and_boundaries():
    # stall_after=0 reports anything still executing as stalled, as `--stall-after 0` does.
    ChoreographyTracker(EventBus(), choreography=ending(("done",)), stall_after=0)
    ChoreographyTracker(EventBus(), stall_after=timedelta(minutes=5), listener_timeout=None)


async def test_stall_after_zero_reports_an_executing_transaction_as_stalled():
    bus = EventBus()
    tracker = ChoreographyTracker(bus, stall_after=0)
    await tracker.start()
    await bus.publish(Event("order.created", saga_id="idle", source="orders"))
    await asyncio.sleep(0.01)
    status = await tracker.status("idle")
    assert status is not None
    assert status.status == "stalled"


# ------------------------------------------------------------------ state and the bus


@pytest.mark.parametrize("option", ["max_transactions", "max_deliveries"])
@pytest.mark.parametrize("value", [-1, 0, 1.5, True, "x"])
def test_in_memory_state_refuses_a_limit_below_one(option, value):
    with pytest.raises(ValueError, match=f"{option} must be an integer > 0, not {value!r}"):
        InMemoryParticipantState(**{option: value})


def test_in_memory_state_accepts_a_limit_of_one():
    state = InMemoryParticipantState(max_transactions=1, max_deliveries=1)
    assert (state.max_transactions, state.max_deliveries) == (1, 1)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("block_timeout_ms", -1, "block_timeout_ms must be an integer >= 0, not -1"),
        ("block_timeout_ms", True, "block_timeout_ms must be an integer >= 0"),
        ("max_stream_length", 0, "max_stream_length must be an integer > 0, not 0"),
        ("max_stream_length", "x", "max_stream_length must be an integer > 0"),
        ("read_count", 0, "read_count must be an integer > 0, not 0"),
        ("read_count", -1, "read_count must be an integer > 0, not -1"),
    ],
)
def test_the_redis_streams_bus_config_refuses_invalid_values(field, value, message):
    with pytest.raises(ValueError, match=message):
        RedisStreamsBusConfig(**{field: value})


def test_the_redis_streams_bus_config_accepts_blocking_until_a_message_arrives():
    config = RedisStreamsBusConfig(block_timeout_ms=0, max_stream_length=1, read_count=1)
    assert config.block_timeout_ms == 0
