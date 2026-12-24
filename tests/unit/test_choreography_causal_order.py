"""The tracker folds a transaction's events in causal order (#748, docs/reference/time-axes.md).

Arrival order never changes the status, the reported order or the start and end of a
transaction; clocks never order events across services; an event that arrives before
its cause waits for it, marked.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime, timedelta

import pytest

from sagaz.choreography import EventBus, TransactionStatus
from sagaz.choreography._causal import CAUSE_PENDING, causal_order, start_event
from sagaz.choreography.events import COMPENSATE, COMPENSATED, Event
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.choreography.tracker import ChoreographyTracker, load_status
from sagaz.core.storage import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from sagaz.core.storage.saga_log._model import Coordination, Transaction
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import ending

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
DONE = frozenset({"c.done"})


def event(kind, event_id, cause=None, source=None, seconds=0, **data) -> Event:
    return Event(
        kind,
        data,
        saga_id="t-1",
        event_id=event_id,
        causation_id=cause,
        source=source,
        created_at=T0 + timedelta(seconds=seconds),
    )


#: A → B → C: three services, each reacting to the previous one.
CHAIN = [
    event("a.started", "a", source="svc-a", seconds=0),
    event("b.done", "b", "a", source="svc-b", seconds=1),
    event("c.done", "c", "b", source="svc-c", seconds=2),
]
#: A → B, then C fails; the compensation order is answered by B, then by A (a chain).
COMPENSATION = [
    event("a.started", "a", source="svc-a", seconds=0),
    event("b.done", "b", "a", source="svc-b", seconds=1),
    event(COMPENSATE, "x", "b", source="svc-c", seconds=2, participant="svc-c"),
    event(COMPENSATED, "y", "x", source="svc-b", seconds=3, participant="svc-b"),
    event(COMPENSATED, "z", "y", source="svc-a", seconds=4, participant="svc-a"),
]


def fold(events) -> TransactionStatus:
    status = TransactionStatus("t-1")
    for one in events:
        status.apply(one, DONE)
    return status


def ids(status: TransactionStatus) -> list[str]:
    return [e["event_id"] for e in status.events]


class TestArrivalOrderChangesNothing:
    @pytest.mark.parametrize(
        ("events", "expected"), [(CHAIN, "completed"), (COMPENSATION, "rolled_back")]
    )
    def test_every_permutation_folds_to_the_same_status(self, events, expected):
        results = set()
        for arrival in itertools.permutations(events):
            status = fold(arrival)
            results.add((status.status, tuple(ids(status)), status.started_at, status.ended_at))
            assert not any(e.get(CAUSE_PENDING) for e in status.events)
            assert status.initiators() == ["svc-a"]
        assert results == {
            (
                expected,
                tuple(e.event_id for e in events),
                events[0].created_at.isoformat(),
                events[-1].created_at.isoformat(),
            )
        }

    def test_the_end_is_not_the_event_that_arrived_last(self):
        late = event("b.audited", "late", "b", source="svc-d", seconds=60)
        status = fold([*CHAIN, late])
        assert status.ended_at == CHAIN[-1].created_at.isoformat()
        assert ids(status) == ["a", "b", "c", "late"]  # recording order: c came first

    def test_an_executing_transaction_has_not_ended(self):
        status = fold(CHAIN[:2])
        assert (status.status, status.started_at, status.ended_at) == (
            "executing",
            T0.isoformat(),
            None,
        )


class TestSkewedClocks:
    def test_an_effect_stamped_before_its_cause_still_follows_it(self):
        # svc-b's clock runs 10 minutes behind svc-a's.
        a = event("a.started", "a", source="svc-a", seconds=600)
        b = event("b.done", "b", "a", source="svc-b", seconds=1)
        c = event("c.done", "c", "b", source="svc-c", seconds=602)
        for arrival in itertools.permutations([a, b, c]):
            status = fold(arrival)
            assert ids(status) == ["a", "b", "c"]
            assert (status.started_at, status.ended_at) == (
                a.created_at.isoformat(),
                c.created_at.isoformat(),
            )

    def test_the_end_of_an_undo_is_its_causally_last_fact(self):
        # svc-a's report is caused by svc-b's, but svc-a's clock is behind.
        events = [*COMPENSATION[:4], event(COMPENSATED, "z", "y", "svc-a", 2, participant="svc-a")]
        status = fold(reversed(events))
        assert status.ended_at == events[-1].created_at.isoformat()


class TestMissingPredecessor:
    def test_an_early_event_is_marked_until_its_cause_arrives(self):
        a, b, c = CHAIN
        status = fold([a, c])
        assert status.status == "completed"  # folded at once
        assert ids(status) == ["a", "c"]
        assert status.events[-1][CAUSE_PENDING] is True
        assert status.ended_at == c.created_at.isoformat()

        status.apply(b, DONE)
        assert ids(status) == ["a", "b", "c"]
        assert not any(CAUSE_PENDING in e for e in status.events)

    def test_it_is_placed_after_the_events_already_recorded(self):
        a, b, c = CHAIN
        unrelated = event("a.audited", "d", "a", source="svc-d", seconds=5)
        status = fold([a, c, unrelated])
        assert ids(status) == ["a", "c", "d"]
        status.apply(b, DONE)
        assert ids(status) == ["a", "d", "b", "c"]  # d was recorded before b

    def test_it_stays_marked_if_the_cause_never_comes(self):
        _, b, c = CHAIN
        status = fold([c])
        status.apply(event("c.audited", "e", "c", source="svc-e", seconds=3), DONE)
        assert ids(status) == ["c", "e"]
        assert status.events[0][CAUSE_PENDING] is True
        assert CAUSE_PENDING not in status.events[1]
        assert status.started_at == c.created_at.isoformat()  # stands in for the start
        assert status.initiators() == []
        status.apply(b, DONE)  # b's own cause (a) never comes either
        assert ids(status) == ["b", "c", "e"]
        assert [CAUSE_PENDING in e for e in status.events] == [True, False, False]

    def test_redelivered_and_cyclic_events_are_kept(self):
        a, b, _ = CHAIN
        status = fold([b, a, b])
        assert ids(status) == ["a", "b", "b"]
        looped = [
            {"event_id": "p", "causation_id": "q", "event_type": "x"},
            {"event_id": "q", "causation_id": "p", "event_type": "x"},
            {"event_id": "s", "causation_id": "q", "event_type": "x"},
        ]
        assert [e["event_id"] for e in causal_order(looped)] == ["p", "q", "s"]

    def test_events_without_a_time_or_a_timezone_still_order_the_start(self):
        found = start_event(
            [
                {"event_id": "u", "causation_id": None, "event_type": "x", "at": None},
                {"event_id": "v", "causation_id": None, "event_type": "x", "at": "2026-01-01"},
            ]
        )
        assert found is not None
        assert found["event_id"] == "u"
        assert start_event([]) is None


class TestConcurrentBranches:
    def test_unrelated_events_keep_their_recording_order(self):
        a = event("a.started", "a", source="svc-a")
        left = event("left.done", "l", "a", source="svc-l", seconds=9)
        right = event("right.done", "r", "a", source="svc-r", seconds=1)
        assert ids(fold([a, left, right])) == ["a", "l", "r"]
        assert ids(fold([right, left, a])) == ["a", "r", "l"]
        assert ids(fold([left, a, right])) == ["a", "l", "r"]


class TestStoredStatuses:
    def test_a_status_stored_before_748_still_loads(self):
        # Arrival order, no marks, no started_at / ended_at.
        old = {
            "correlation_id": "t-1",
            "tenant_id": "default",
            "status": "compensated",
            "events": [
                {"event_type": "b.done", "event_id": "b", "source": "svc-b",
                 "at": "2026-01-01T12:00:01+00:00", "causation_id": "a"},
                {"event_type": "a.started", "event_id": "a", "source": "svc-a",
                 "at": "2026-01-01T12:00:00+00:00", "causation_id": None},
                {"event_type": COMPENSATED, "event_id": "y", "source": "svc-a",
                 "at": "2026-01-01T12:00:03+00:00", "causation_id": "x"},
            ],
            "participants": ["svc-b", "svc-a"],
            "failure": {"participant": "svc-b"},
            "compensated_by": {"svc-a": {"participant": "svc-a"}},
            "completion_seen": False,
            "pivots": [],
        }  # fmt: skip
        status = TransactionStatus.from_dict(old)
        assert status.status == "rolled_back"
        assert ids(status) == ["a", "b", "y"]
        assert status.events[-1][CAUSE_PENDING] is True  # its order was never recorded
        assert status.started_at == "2026-01-01T12:00:00+00:00"
        assert status.ended_at == "2026-01-01T12:00:03+00:00"
        assert TransactionStatus.from_dict(status.to_dict()) == status


@pytest.mark.parametrize("backend", ["memory", "storage"])
async def test_the_tracker_orders_causally_whatever_the_arrival(backend):
    for number, arrival in enumerate(itertools.permutations(COMPENSATION)):
        storage = InMemorySagaStorage() if backend == "storage" else None
        tracker = ChoreographyTracker(EventBus(), storage=storage, choreography=ending(DONE))
        for one in arrival:
            await tracker.observe(one)
        status = await tracker.status("t-1")
        assert status is not None, number
        assert (status.status, ids(status)) == ("rolled_back", ["a", "b", "x", "y", "z"])
        assert status.ended_at == COMPENSATION[-1].created_at.isoformat()
        if storage is not None:
            assert await load_status(storage, "t-1") == status


async def test_the_log_tracker_stamps_the_causal_end_on_the_row():
    log = InMemorySagaLogStore()
    tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
    a, b, c = CHAIN
    row = Transaction("t-1", "a.started", Coordination.CHOREOGRAPHED, initiator="svc-a")
    row.started_at = T0
    late = event("b.audited", "late", "b", source="svc-d", seconds=60)
    with tenant_scope("default"):
        for index, one in enumerate([c, late, a, b]):  # c is recorded first
            first = row if index == 0 else None
            await log.write(LogWrite(transaction=first, events=[to_log_event(one)]))
            await tracker.observe(one)
        status = await tracker.status("t-1")
        transaction = await log.get_transaction("t-1")
    assert status is not None
    assert transaction is not None
    assert ids(status) == ["a", "b", "c", "late"]
    assert (transaction.status, transaction.ended_at) == ("completed", c.created_at)


def test_the_cli_lists_events_in_causal_order_and_marks_the_early_ones(tmp_path):
    from click.testing import CliRunner

    from sagaz.cli.app import cli
    from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

    path = tmp_path / "tracker.db"

    async def record() -> None:
        async with SQLiteSagaStorage(str(path)) as storage:
            tracker = ChoreographyTracker(EventBus(), storage=storage, choreography=ending(DONE))
            for one in (CHAIN[2], CHAIN[0]):  # c arrives first, b never does
                await tracker.observe(one)

    asyncio.run(record())
    args = ["choreography", "status", "t-1", "--storage-url", f"sqlite://{path}", "--events"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    lines = [line.strip() for line in result.output.splitlines() if line.startswith("    ")]
    assert lines == [  # c was recorded first: it stays first, marked
        f"{CHAIN[2].created_at.isoformat()}  c.done  (svc-c)  [cause pending]",
        f"{T0.isoformat()}  a.started  (svc-a)",
    ]


def test_analytics_take_the_start_and_end_from_the_tracker():
    pytest.importorskip("duckdb")
    from sagaz.analytics._choreography import choreography_rows

    status = fold([*COMPENSATION, event("b.audited", "late", "b", source="svc-b", seconds=60)])
    assert status.status == "rolled_back"
    record = {"saga_id": "t-1", "saga_name": "choreography", "context": status.to_dict()}
    transaction, events, _ = choreography_rows(record)
    naive = T0.replace(tzinfo=None)
    assert (transaction["started_at"], transaction["ended_at"]) == (
        naive,
        naive + timedelta(seconds=4),  # z, not the late audit
    )
    assert [e["event_id"] for e in events] == ["a", "b", "x", "y", "z", "late"]

    old = {**status.to_dict(), "started_at": None, "ended_at": None}  # before #748
    transaction, _, _ = choreography_rows({**record, "context": old})
    assert transaction["ended_at"] == naive + timedelta(seconds=60)
