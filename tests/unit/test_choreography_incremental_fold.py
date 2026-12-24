"""The tracker folds each transaction incrementally (#738).

On the unified log it reads only the entries after the last one it folded; on a saga
storage it rewrites a record of bounded size. Either way the status is the one a full
fold gives: randomized scenarios (fixed seeds) with out-of-order causal arrivals,
redeliveries, compensations and late pivot notices compare the two after every event,
and compare both with the fold before #738, which sorted the whole history again for
each event. ``tests/integration/test_choreography_incremental_fold_postgresql.py``
re-runs the classes here on PostgreSQL.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from sagaz.choreography import EventBus, TransactionStatus
from sagaz.choreography import tracker as tracker_module
from sagaz.choreography._causal import CAUSE_PENDING, append, causal_order
from sagaz.choreography._fold import STORED_EVENTS, LogFolds, fold_log
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, Event
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.choreography.tracker import ChoreographyTracker, load_status, status_from_log
from sagaz.core.storage import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from sagaz.core.storage.saga_log._model import Coordination, Transaction
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import ending
from tests.unit._redis_log import redis_log

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
DONE = frozenset({"order.done"})
SOURCES = ("svc-a", "svc-b", "svc-c", "svc-d")
#: Scenarios per backend: the slower stores run fewer.
SCENARIOS = {"memory": 150, "sqlite": 25, "postgresql": 15}


# -- fixtures (the PostgreSQL module overrides ``log`` and ``storage``) --------------------


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = (
        redis_log() if request.param == "redis" else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield store
    await store.close()


@pytest.fixture(params=["memory", "sqlite"])
async def storage(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaStorage()
        return
    from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

    async with SQLiteSagaStorage(str(tmp_path / "tracker.db")) as store:
        yield store


@pytest.fixture
def fixed_clock(monkeypatch):
    """The tracker's clock, fixed: two folds of the same arrivals record the same times."""
    monkeypatch.setattr("sagaz.choreography._lateness.utcnow", lambda: T0)


def scenarios(store: object) -> int:
    name = type(store).__name__.lower()
    kind = next((k for k in SCENARIOS if k in name), "memory")
    return SCENARIOS[kind]


# -- scenarios ------------------------------------------------------------------------------


def make(kind, event_id, cause, source, seconds, cid, **data) -> Event:
    return Event(
        kind,
        data,
        saga_id=cid,
        event_id=event_id,
        causation_id=cause,
        source=source,
        created_at=T0 + timedelta(seconds=seconds),
    )


def scenario(rng: random.Random, cid: str, size: int | None = None) -> list[Event]:
    """One transaction's events, in causal order: a tree of business events, then maybe
    a completion, or a compensation answered by every participant, with or without a
    pivot notice."""
    events = [make("order.placed", f"{cid}-e0", None, "svc-a", 0, cid)]
    for i in range(1, size or rng.randint(2, 10)):
        cause = rng.choice(events)
        source = rng.choice(SOURCES)
        events.append(make(f"step.{i}", f"{cid}-e{i}", cause.event_id, source, i, cid))
    if rng.random() < 0.25:  # a second initiator
        events.append(make("audit.opened", f"{cid}-r2", None, "svc-d", rng.randint(0, 5), cid))
    outcome = rng.choice(["complete", "compensate", "pivot", "open"])
    if outcome == "complete":
        cause = rng.choice(events).event_id
        events.append(make("order.done", f"{cid}-done", cause, "svc-c", 50, cid))
    elif outcome in ("compensate", "pivot"):
        events.extend(compensation(rng, cid, events, pivot=outcome == "pivot"))
    return events


def compensation(rng: random.Random, cid: str, events: list[Event], *, pivot: bool) -> list:
    participants = sorted({e.source for e in events if e.source})
    failed = rng.choice(participants)
    cause = rng.choice(events).event_id
    order = make(COMPENSATE, f"{cid}-x", cause, failed, 60, cid, participant=failed, reason="no")
    tail: list[Event] = [order]
    for n, name in enumerate(p for p in participants if p != failed):
        data = {"participant": name, "undone": ["s"], "failed": ["s"] if rng.random() < 0.1 else []}
        report = make(COMPENSATED, f"{cid}-y{n}", order.event_id, name, 61 + n, cid, **data)
        tail.append(report)
    if pivot:  # caused by a business event: it may arrive after the compensation
        cause = rng.choice(events)
        data = {"participant": cause.source, "pivot_event_type": cause.event_type}
        tail.append(make(PIVOTED, f"{cid}-pv", cause.event_id, cause.source, 59, cid, **data))
    return tail


def arrival(rng: random.Random, events: list[Event], late_pivot: bool = True) -> list[Event]:
    """*events* in a random recording order; a pivot notice last, half of the time."""
    shuffled = rng.sample(events, len(events))
    pivots = [e for e in shuffled if e.event_type == PIVOTED]
    if late_pivot and pivots and rng.random() < 0.5:
        shuffled = [e for e in shuffled if e.event_type != PIVOTED] + pivots
    return shuffled


def batches(rng: random.Random, events: list[Event]) -> list[list[Event]]:
    """*events* cut into log writes of one to three events."""
    cut, start = [], 0
    while start < len(events):
        size = rng.randint(1, 3)
        cut.append(events[start : start + size])
        start += size
    return cut


def with_redeliveries(rng: random.Random, events: list[Event]) -> list[Event]:
    """*events* with some delivered again, later."""
    delivered = list(events)
    for event in events:
        if rng.random() < 0.3:
            delivered.insert(rng.randint(delivered.index(event), len(delivered)), event)
    return delivered


def row(cid: str) -> Transaction:
    created = Transaction(cid, "order.placed", Coordination.CHOREOGRAPHED, initiator="svc-a")
    created.started_at = T0
    return created


async def write(log, cid: str, events: list[Event], first: bool) -> None:
    transaction = row(cid) if first else None
    await log.write(LogWrite(transaction=transaction, events=[to_log_event(e) for e in events]))


def old_append(events, new):
    """The fold before #738: the whole history sorted again for each event."""
    return causal_order([*events, new])


def blank(correlation_id: str, tenant_id: str) -> TransactionStatus:
    return TransactionStatus(correlation_id, tenant_id=tenant_id)


async def full_folds(log, cid: str, monkeypatch) -> tuple[TransactionStatus, TransactionStatus]:
    """The transaction folded from its first entry, now and as before #738."""
    full = await fold_log(log, cid, DONE, blank)
    with monkeypatch.context() as patched:
        patched.setattr("sagaz.choreography._fold.append", old_append)
        before = await fold_log(log, cid, DONE, blank)
    assert full is not None
    assert before is not None
    return full.status, before.status


def cached(tracker: ChoreographyTracker, cid: str) -> TransactionStatus:
    return tracker._folds._folds[("default", cid)].status


# -- the causal append ----------------------------------------------------------------------


class TestCausalAppend:
    @pytest.mark.parametrize("acyclic", [True, False], ids=["acyclic", "with-cycles"])
    def test_append_is_a_full_sort(self, acyclic):
        rng = random.Random(738)
        for _ in range(3000):
            ids = [f"e{i}" for i in range(rng.randint(1, 7))]
            causes = {
                x: rng.choice([*(ids[:i] if acyclic else ids), None, None, "lost"])
                for i, x in enumerate(ids)
            }
            ordered: list[dict] = []
            for _ in range(rng.randint(1, 10)):
                new_id = rng.choice(ids)
                cause = causes[new_id] if rng.random() < 0.9 else rng.choice(ids)  # malformed
                new = {"event_type": "t", "event_id": new_id, "causation_id": cause, "at": "x"}
                expected = causal_order([*ordered, new])
                ordered = append(ordered, new)
                assert ordered == expected

    def test_the_usual_arrival_is_appended_without_a_sort(self, monkeypatch):
        def no_sort(events):
            message = "sorted again"
            raise AssertionError(message)

        monkeypatch.setattr("sagaz.choreography._causal.causal_order", no_sort)
        ordered: list[dict] = []
        for i in range(50):
            new = {"event_type": "t", "event_id": f"e{i}", "causation_id": f"e{i // 2}"}
            ordered = append(ordered, new if i else {**new, "causation_id": None})
        assert [e["event_id"] for e in ordered] == [f"e{i}" for i in range(50)]

    def test_a_cause_that_arrives_late_sorts_again(self):
        effect = {"event_type": "t", "event_id": "b", "causation_id": "a"}
        ordered = append([], effect)
        assert ordered[0][CAUSE_PENDING] is True
        ordered = append(ordered, {"event_type": "t", "event_id": "a", "causation_id": None})
        assert [e["event_id"] for e in ordered] == ["a", "b"]
        assert CAUSE_PENDING not in ordered[1]


# -- on the unified log ---------------------------------------------------------------------


class TestLogFold:
    async def test_the_incremental_fold_equals_the_full_fold(self, log, monkeypatch):
        rng = random.Random(7380)
        with tenant_scope("default"):
            for number in range(scenarios(log)):
                cid = f"t-{number}-{uuid4().hex[:6]}"
                tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
                events = scenario(rng, cid)
                written: list[Event] = []
                for index, batch in enumerate(batches(rng, arrival(rng, events))):
                    await write(log, cid, batch, first=index == 0)
                    written.extend(batch)
                    for event in with_redeliveries(rng, batch):
                        await tracker.observe(event)
                    full, before = await full_folds(log, cid, monkeypatch)
                    assert cached(tracker, cid).to_dict() == full.to_dict(), (number, written)
                    assert full.to_dict() == before.to_dict(), (number, written)
                    transaction = await log.get_transaction(cid)
                    assert transaction is not None
                    assert transaction.status == full.status, (number, written)
                assert full.event_count == len(events)

    async def test_a_late_pivot_notice_keeps_what_it_committed(self, log):
        cid = f"t-{uuid4().hex[:8]}"
        a = make("order.placed", f"{cid}-a", None, "svc-a", 0, cid)
        b = make("step.b", f"{cid}-b", a.event_id, "svc-b", 1, cid)
        order = make(COMPENSATE, f"{cid}-x", b.event_id, "svc-c", 2, cid, participant="svc-c")
        reports = [
            make(COMPENSATED, f"{cid}-y{i}", order.event_id, p, 3, cid, participant=p)
            for i, p in enumerate(["svc-a", "svc-b"])
        ]
        pivot = make(PIVOTED, f"{cid}-pv", b.event_id, "svc-b", 1, cid, participant="svc-b")
        tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
        seen = []
        with tenant_scope("default"):
            for index, event in enumerate([a, b, order, *reports, pivot]):
                await write(log, cid, [event], first=index == 0)
                await tracker.observe(event)
                transaction = await log.get_transaction(cid)
                assert transaction is not None
                seen.append(transaction.status)
        assert seen[-2:] == ["rolled_back", "partially_committed"]

    async def test_each_event_reads_only_what_is_new(self, log):
        """Rows read per event: O(1) amortized, where it was O(n) (#738)."""
        reads: list[int] = []
        events_of = log.events

        async def counted(transaction_id, after_sequence=0):
            found = await events_of(transaction_id, after_sequence)
            reads.append(len(found))
            return found

        log.events = counted
        cid = f"t-{uuid4().hex[:8]}"
        n = 60
        chain = [make("order.placed", f"{cid}-e0", None, "svc-a", 0, cid)]
        for i in range(1, n):
            chain.append(make(f"step.{i}", f"{cid}-e{i}", chain[-1].event_id, "svc-b", i, cid))
        chain.append(make("order.done", f"{cid}-done", chain[-1].event_id, "svc-c", n, cid))
        tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
        with tenant_scope("default"):
            for index, event in enumerate(chain):
                await write(log, cid, [event], first=index == 0)
                await tracker.observe(event)
            entries = len(await events_of(cid))
        observed = len(chain)
        assert len(reads) == observed  # one read per event
        # Each read: the last entry folded again, then what is new (each entry once).
        assert sum(reads) <= entries + observed
        assert max(reads) <= 3
        # A full fold per event read 1 + 2 + ... + n rows: 1891 for these 61 events.
        assert sum(reads) < observed * (observed + 1) // 2 // 10

    async def test_two_trackers_and_a_restart_agree_with_the_full_fold(self, log, monkeypatch):
        rng = random.Random(7381)
        cid = f"t-{uuid4().hex[:8]}"
        events = scenario(rng, cid, size=12)
        one = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
        two = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
        with tenant_scope("default"):
            for index, event in enumerate(arrival(rng, events)):
                await write(log, cid, [event], first=index == 0)
                await (one if index % 2 else two).observe(event)
                if index == len(events) // 2:
                    one = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
            for tracker in (one, two):  # each sees the other's lifecycle entries, skipped
                await tracker.observe(events[0])  # a redelivery
            full, _ = await full_folds(log, cid, monkeypatch)
            transaction = await log.get_transaction(cid)
        assert cached(one, cid).to_dict() == full.to_dict()
        assert cached(two, cid).to_dict() == full.to_dict()
        assert transaction is not None
        assert transaction.status == full.status

    async def test_a_cache_from_another_log_is_folded_again(self, log):
        """A transaction recreated under the same id, or a log restored: never a stale fold."""
        cid = f"t-{uuid4().hex[:8]}"
        folds = LogFolds(blank)
        other = InMemorySagaLogStore()
        with tenant_scope("default"):
            first = [make("order.placed", f"{cid}-old{i}", None, "svc-z", i, cid) for i in range(5)]
            await write(other, cid, first, first=True)
            stale = await folds.status(other, row(cid), DONE)
            assert stale is not None
            assert stale.participants == ["svc-z"]
            events = [make("order.placed", f"{cid}-e0", None, "svc-a", 0, cid)]
            events += [make(f"s.{i}", f"{cid}-e{i}", f"{cid}-e0", "svc-b", i, cid) for i in (1, 2)]
            for index, event in enumerate(events):
                await write(log, cid, [event], first=index == 0)
            status = await folds.status(log, row(cid), DONE)  # same id, same row times
            restarted = row(cid)
            restarted.started_at = T0 + timedelta(hours=1)
            again = await folds.status(log, restarted, DONE)
        assert status is not None
        assert again is not None
        assert status.participants == ["svc-a", "svc-b"]
        assert status.event_count == 3
        assert again.to_dict() == status.to_dict()

    async def test_the_cache_is_bounded(self, log):
        folds = LogFolds(blank, limit=3)
        with tenant_scope("default"):
            for n in range(5):
                cid = f"t-{n}-{uuid4().hex[:6]}"
                await write(log, cid, [make("order.placed", f"{cid}-a", None, "a", 0, cid)], True)
                assert await folds.status(log, row(cid), DONE) is not None
        assert len(folds) == 3

    async def test_status_from_log_still_folds_everything(self, log):
        cid = f"t-{uuid4().hex[:8]}"
        a = make("order.placed", f"{cid}-a", None, "svc-a", 0, cid)
        done = make("order.done", f"{cid}-d", a.event_id, "svc-b", 1, cid)
        with tenant_scope("default"):
            await write(log, cid, [done], first=True)  # the effect is recorded first
            await write(log, cid, [a], first=False)
            status = await status_from_log(log, cid, DONE)
        assert status is not None
        assert [e["event_id"] for e in status.events] == [a.event_id, done.event_id]
        assert (status.status, status.event_count) == ("completed", 2)


# -- on a saga storage ----------------------------------------------------------------------


class TestStoredFold:
    async def test_the_stored_status_equals_the_full_fold(self, storage, fixed_clock, monkeypatch):
        rng = random.Random(7382)
        for number in range(scenarios(storage)):
            cid = f"t-{number}-{uuid4().hex[:6]}"
            events = scenario(rng, cid)
            delivered = with_redeliveries(rng, arrival(rng, events))
            tracker = ChoreographyTracker(EventBus(), storage=storage, choreography=ending(DONE))
            reference = TransactionStatus(cid)
            with monkeypatch.context() as patched:
                patched.setattr("sagaz.choreography._fold.append", old_append)
                for event in delivered:
                    reference.apply(event, DONE, T0)
            for event in delivered:
                await tracker.observe(event)
            stored = await load_status(storage, cid)
            assert stored is not None
            assert stored.to_dict() == reference.to_dict(), (number, delivered)

    async def test_a_record_stays_bounded_and_the_status_exact(self, storage, fixed_clock):
        rng = random.Random(7383)
        cid = f"t-{uuid4().hex[:8]}"
        events = scenario(rng, cid, size=3 * STORED_EVENTS)
        delivered = list(events)  # in causal order, but for a few effects before their cause
        for i in rng.sample(range(1, len(events) - 1), 10):
            delivered[i], delivered[i + 1] = delivered[i + 1], delivered[i]
        written: list[int] = []
        save = storage.save_saga_state

        async def counted(saga_id, saga_name, status, steps, context, *args, **kwargs):
            written.append(len(context["events"]))
            await save(saga_id, saga_name, status, steps, context, *args, **kwargs)

        storage.save_saga_state = counted
        tracker = ChoreographyTracker(EventBus(), storage=storage, choreography=ending(DONE))
        memory = ChoreographyTracker(EventBus(), choreography=ending(DONE))  # keeps every event
        for event in delivered:
            await tracker.observe(event)
            await memory.observe(event)
        stored = await load_status(storage, cid)
        whole = await memory.status(cid)
        assert stored is not None
        assert whole is not None
        assert max(written) <= STORED_EVENTS + 20  # it never grows with the events
        assert written[-1] < len(events)
        same = ("status", "failure", "compensated_by", "participants", "pivots", "event_count")
        assert {k: getattr(stored, k) for k in same} == {k: getattr(whole, k) for k in same}
        assert (stored.started_at, stored.ended_at) == (whole.started_at, whole.ended_at)
        assert stored.initiators() == whole.initiators()
        assert stored.event_count == len(events)
        assert not any(CAUSE_PENDING in e for e in stored.events)  # causes were dropped
        kept = [e["event_id"] for e in stored.events]
        assert kept == [e["event_id"] for e in whole.events if e["event_id"] in set(kept)]
        assert kept[-STORED_EVENTS:] == [e["event_id"] for e in whole.events][-STORED_EVENTS:]

    async def test_a_record_stored_before_738_still_loads_and_folds_on(self, storage):
        """Every event, in arrival order, no marks, no count, the pre-2.6.0 status name."""
        cid = f"t-{uuid4().hex[:8]}"
        at = T0.isoformat()
        old = {
            "correlation_id": cid,
            "tenant_id": "default",
            "status": "compensated",
            "events": [
                {"event_type": COMPENSATED, "event_id": "y", "source": "svc-a", "at": at,
                 "causation_id": "x"},
                {"event_type": "order.placed", "event_id": "a", "source": "svc-a", "at": at,
                 "causation_id": None},
                {"event_type": COMPENSATE, "event_id": "x", "source": "svc-b", "at": at,
                 "causation_id": "a"},
            ],
            "participants": ["svc-a"],
            "failure": {"participant": "svc-b"},
            "compensated_by": {"svc-a": {"participant": "svc-a"}},
            "completion_seen": False,
        }  # fmt: skip
        from sagaz.core.types import SagaStatus

        await storage.save_saga_state(cid, "choreography", SagaStatus.ROLLED_BACK, [], old)
        status = await load_status(storage, cid)
        assert status is not None
        assert (status.status, status.event_count) == ("rolled_back", 3)
        assert [e["event_id"] for e in status.events] == ["a", "x", "y"]
        tracker = ChoreographyTracker(EventBus(), storage=storage, choreography=ending(DONE))
        late = make("audit.noted", "z", "y", "svc-a", 5, cid)
        await tracker.observe(late)
        status = await load_status(storage, cid)
        assert status is not None
        assert (status.status, status.event_count) == ("rolled_back", 4)
        assert [e["event_id"] for e in status.events] == ["a", "x", "y", "z"]

    async def test_a_restart_folds_on_from_the_record(self, storage, fixed_clock):
        rng = random.Random(7384)
        cid = f"t-{uuid4().hex[:8]}"
        events = scenario(rng, cid, size=8)
        delivered = arrival(rng, events)
        memory = ChoreographyTracker(EventBus(), choreography=ending(DONE))
        for index, event in enumerate(delivered):  # a new tracker every other event
            if index % 2 == 0:
                tracker = ChoreographyTracker(
                    EventBus(), storage=storage, choreography=ending(DONE)
                )
            await tracker.observe(event)
            await memory.observe(event)
        assert await load_status(storage, cid) == await memory.status(cid)


async def test_listeners_get_a_copy_of_the_status():
    """The tracker keeps folding its own status while a listener holds the change."""
    seen = []

    class Listener:
        async def on_saga_start(self, saga_name, saga_id, ctx):
            seen.append(ctx)

    tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), listeners=[Listener()])
    a = make("order.placed", "a", None, "svc-a", 0, "t-1")
    change = tracker_module._change(True, None, TransactionStatus("t-1"))
    assert change is not None
    status = TransactionStatus("t-1")
    status.apply(a, DONE)
    copied = tracker_module._change(True, None, status)
    assert copied is not None
    status.apply(make("step.b", "b", "a", "svc-b", 1, "t-1"), DONE)
    assert [e["event_id"] for e in copied.status.events] == ["a"]
    assert copied.status.participants == ["svc-a"]
    assert tracker_module._change(False, "executing", status) is None  # nothing to tell
    await tracker.observe(a)
    assert len(seen) == 1
