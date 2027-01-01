"""Derived ids (ADR-046 section 5) and the ``step()`` contract (section 1), #1117."""

from __future__ import annotations

import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from sagaz import kernel as k
from sagaz.core.storage.canonical import canonical_value as reexported
from sagaz.kernel._canonical_value import canonical_value

T0 = datetime(2027, 1, 1, tzinfo=UTC)


def test_the_namespace_is_the_documented_uuid5():
    expected = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/brunolnetto/sagaz/kernel")
    assert expected == k.SAGAZ_NAMESPACE


def test_a_derived_id_is_uuid5_over_transaction_participant_and_counter():
    minted = k.derive_id("tx-1", "orders", 3)
    assert minted == str(uuid.uuid5(k.SAGAZ_NAMESPACE, "tx-1/orders/3"))
    assert uuid.UUID(minted).version == 5


def test_derived_ids_differ_by_each_input():
    ids = {k.derive_id(t, p, n) for t in ("a", "b") for p in ("x", "y") for n in (0, 1)}
    assert len(ids) == 8


def test_a_derived_id_is_the_same_in_another_process():
    code = "from sagaz.kernel import derive_id; print(derive_id('tx-1', 'orders', 3))"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    ).stdout.strip()
    assert out == k.derive_id("tx-1", "orders", 3)


@pytest.mark.parametrize("counter", [-1, True, 1.0, "1"])
def test_the_counter_is_a_non_negative_int(counter):
    with pytest.raises(ValueError, match="counter"):
        k.derive_id("tx", "p", counter)


def test_minting_counts_in_the_state():
    state = replace(k.empty_state(), transaction_id="tx-1")
    first, state = k.mint_id(state, "")
    second, state = k.mint_id(state, "")
    assert state.next_id == 2
    assert [first, second] == [k.derive_id("tx-1", "", 0), k.derive_id("tx-1", "", 1)]


def test_check_now_returns_utc_and_refuses_naive_and_earlier_instants():
    state = replace(k.empty_state(), last_now=T0)
    plus_one = timezone(timedelta(hours=1))
    assert k.check_now(state, datetime(2027, 1, 1, 1, tzinfo=plus_one)) == T0
    assert k.check_now(state, T0).tzinfo is UTC
    with pytest.raises(ValueError, match="before"):
        k.check_now(state, T0 - timedelta(microseconds=1))
    with pytest.raises(ValueError, match="aware"):
        k.check_now(state, datetime(2027, 1, 2))  # noqa: DTZ001 - the naive value under test


def test_a_function_of_the_signature_is_a_step():
    def step(plan, state, event, now):
        return state, (k.RunStep("a", 0),)

    typed: k.Step = step
    assert typed(k.SagaPlan("s", ()), k.empty_state(), k.Recovered(), T0)[1] == (k.RunStep("a", 0),)


def test_the_empty_state_is_pending_at_the_epoch():
    state = k.empty_state()
    assert (state.status, state.last_now, state.next_id) == ("pending", k.EPOCH, 0)


def test_canonical_value_keeps_its_storage_import_path():
    assert reexported is canonical_value is k.canonical_value
