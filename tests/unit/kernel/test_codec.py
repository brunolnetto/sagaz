"""Canonical bytes of the kernel's values and back (ADR-046 section 6, #1117)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from sagaz import kernel as k
from sagaz.kernel._schema import KernelValue, schema
from tests.unit.kernel._samples import (
    COMMANDS,
    EVENTS,
    PARTICIPANT_COMMANDS,
    PARTICIPANT_EVENTS,
    PARTICIPANT_PLAN,
    PARTICIPATION,
    PLAN,
    STATE,
    T0,
)

ALL_EVENTS = [*EVENTS, *PARTICIPANT_EVENTS]
ALL_COMMANDS = [*COMMANDS, *PARTICIPANT_COMMANDS]

VALUES: list[KernelValue] = [
    PLAN,
    STATE,
    k.empty_state(),
    PARTICIPANT_PLAN,
    PARTICIPATION,
    k.empty_participation(),
    *ALL_EVENTS,
    *ALL_COMMANDS,
]


@pytest.mark.parametrize("value", VALUES, ids=lambda v: type(v).__name__)
def test_every_value_round_trips_to_the_same_bytes(value):
    data = k.to_canonical(value)
    back = k.from_canonical(data, type(value))
    assert back == value
    assert k.to_canonical(back) == data


def test_the_samples_cover_every_event_and_command():
    classes = {cls for cls in KernelValue._registry.values() if cls.__module__.startswith("sagaz.")}
    tagged = {c for c in classes if issubclass(c, k.KernelEvent | k.Command)}
    tagged -= {k.KernelEvent, k.Command}
    assert tagged == {type(v) for v in [*ALL_EVENTS, *ALL_COMMANDS]}


@pytest.mark.parametrize("value", [*ALL_EVENTS, *ALL_COMMANDS], ids=lambda v: type(v).__name__)
def test_a_tagged_base_decodes_its_subclasses(value):
    base = k.KernelEvent if isinstance(value, k.KernelEvent) else k.Command
    assert k.from_canonical(k.to_canonical(value), base) == value


def test_a_command_list_keeps_its_emission_order():
    data = k.commands_to_canonical(reversed(COMMANDS))
    assert k.commands_from_canonical(data) == tuple(reversed(COMMANDS))
    assert [c["type"] for c in json.loads(data)] == [type(c).__name__ for c in reversed(COMMANDS)]


def test_the_canonical_form_is_sorted_compact_utf8():
    data = k.to_canonical(k.Start("tx-é", {"b": 1, "a": "ü"}))
    assert data == '{"context":{"a":"ü","b":1},"transaction_id":"tx-é","type":"Start"}'.encode()


def test_the_state_carries_its_version_and_its_timers_due_times():
    body = json.loads(k.to_canonical(STATE))
    assert body["kernel"] == k.KERNEL_VERSION == 2
    assert body["timers"] == {
        "deadline": "2027-01-01T00:05:00+00:00",
        "timeout:charge:1": "2027-01-01T00:00:31+00:00",
    }
    assert body["last_now"] == "2027-01-01T00:00:00+00:00"


def test_durations_are_integer_microseconds():
    body = json.loads(k.to_canonical(PLAN))
    assert body["grace"] == 2_000_000
    assert body["steps"][0]["retry"]["slow_interval"] == 5 * 86_400 * 1_000_000
    assert json.loads(k.to_canonical(EVENTS[2]))["retry_after"] == 1_500_000


def test_an_aware_datetime_is_kept_in_utc():
    assert STATE.last_now == T0
    assert STATE.last_now.tzinfo is UTC


def test_a_naive_datetime_is_refused():
    with pytest.raises(ValueError, match="aware"):
        k.ScheduleTimer("t", datetime(2027, 1, 1))  # noqa: DTZ001 - the naive value under test


def test_a_naive_datetime_is_refused_when_decoding():
    data = b'{"due_at":"2027-01-01T00:00:00","key":"t","type":"ScheduleTimer"}'
    with pytest.raises(ValueError, match="aware"):
        k.from_canonical(data, k.Command)


@pytest.mark.parametrize(
    ("build", "error"),
    [
        (lambda: k.RunStep("a", True), TypeError),  # a bool is not an int
        (lambda: k.RunStep(1, 0), TypeError),
        (lambda: k.StepFailed("a", 0, "E", "m", permanent=1), TypeError),
        (lambda: k.StepFailed("a", 0, "E", "m", True, 1.5), TypeError),
        (lambda: k.Start("tx", {"when": T0}), TypeError),  # payloads are plain JSON
        (lambda: k.Start("tx", {1: "a"}), TypeError),
        (lambda: k.Start("tx", ["a"]), TypeError),
        (lambda: k.StepSucceeded("a", 0, float("nan")), ValueError),
        (lambda: k.StepSucceeded("a", 0, {1, 2}), TypeError),
        (lambda: k.PlanStep("a", depends_on="b"), TypeError),
        (lambda: k.PlanStep("a", retry={"max_retries": 1}), TypeError),
    ],
)
def test_values_refuse_what_their_fields_do_not_admit(build, error):
    with pytest.raises(error):
        build()


def test_payloads_are_frozen():
    state = k.Start("tx", {"items": [1, {"a": 2}]})
    with pytest.raises(TypeError):
        state.context["x"] = 1  # type: ignore[index]
    assert state.context["items"] == (1, {"a": 2})
    with pytest.raises(AttributeError):
        state.transaction_id = "other"  # type: ignore[misc]


def test_a_timestamp_string_in_a_payload_is_normalized_at_construction():
    start = k.Start("tx", {"created_at": "2027-01-01T03:00:00+03:00"})
    assert start.context["created_at"] == "2027-01-01T00:00:00+00:00"
    assert k.from_canonical(k.to_canonical(start), k.Start) == start


@pytest.mark.parametrize(
    ("data", "kind", "match"),
    [
        (b'{"key":"t","type":"RunStep"}', k.KernelEvent, "not a KernelEvent"),
        (b'{"key":"t","type":"Nope"}', k.Command, "not a Command"),
        (b'{"key":"t"}', k.Command, "not a Command"),
        (b'{"key":"t","extra":1,"type":"CancelTimer"}', k.Command, "fields"),
        (b'{"type":"CancelTimer"}', k.Command, "fields"),
        (b'{"step":"a","attempt":NaN,"type":"RunStep"}', k.Command, "NaN"),
    ],
)
def test_decoding_refuses_malformed_data(data, kind, match):
    with pytest.raises((ValueError, TypeError), match=match):
        k.from_canonical(data, kind)


def test_decoding_refuses_another_state_version():
    body = json.loads(k.to_canonical(STATE))
    body["kernel"] = k.KERNEL_VERSION + 1
    with pytest.raises(ValueError, match="version"):
        k.from_canonical(json.dumps(body).encode(), k.KernelState)


def test_decoding_refuses_a_non_object_and_a_non_list():
    with pytest.raises(TypeError):
        k.from_canonical(b"[]", k.KernelState)
    with pytest.raises(TypeError):
        k.commands_from_canonical(b"{}")


def test_no_tagged_value_has_a_field_named_like_its_reserved_key():
    for cls in KernelValue._registry.values():
        names = {name for name, _ in schema(cls)} if hasattr(cls, "__dataclass_fields__") else set()
        if issubclass(cls, k.KernelEvent | k.Command):
            assert "type" not in names
        if issubclass(cls, k.KernelState):
            assert "kernel" not in names


def test_a_duration_keeps_microseconds():
    event = k.StepFailed("a", 0, "E", "m", False, timedelta(microseconds=3))
    assert json.loads(k.to_canonical(event))["retry_after"] == 3
    assert k.from_micros(3) == timedelta(microseconds=3)
    with pytest.raises(TypeError):
        k.from_micros(1.0)  # type: ignore[arg-type]


def test_a_participation_carries_its_own_version():
    body = json.loads(k.to_canonical(PARTICIPATION))
    assert body["kernel"] == k.PARTICIPATION_VERSION
    body["kernel"] = k.PARTICIPATION_VERSION + 1
    with pytest.raises(ValueError, match="kernel state version"):
        k.decode(k.Participation, body)
