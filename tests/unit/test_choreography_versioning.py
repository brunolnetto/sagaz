"""Versioning a choreography's protocol (#758, ADR-044 section 4).

The compatibility classes and the release diff, the stamp ``"<name>@<version>"`` on
every event an engine bound to a blueprint publishes, the warning when a participant
receives another major, and the deprecation of ``completion_events=`` on the engine and
the tracker in favour of the blueprint.
"""

from __future__ import annotations

import logging
import warnings
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY

import sagaz.choreography._stamp as _stamp
from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    ChoreographedSaga,
    Choreography,
    ChoreographyEngine,
    ChoreographyReleaseError,
    ChoreographyTracker,
    Event,
    EventBus,
    ProtocolChange,
    ReleaseDiff,
    Role,
)
from sagaz.choreography.protocol import CHANGE_KINDS
from sagaz.core.exceptions import SagaDefinitionError

ROLES = {
    "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
    "inventory": Role(handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}),
    "payments": Role(handles={"stock.reserved": {"payment.done"}}, pivots={"stock.reserved"}),
}


def blueprint(
    version: str = "1.2.0",
    *,
    name: str = "checkout",
    drop: tuple[str, ...] = (),
    completion: frozenset[str] = frozenset({"order.completed"}),
    description: str = "",
    **roles: Role,
) -> Choreography:
    merged = {k: v for k, v in {**ROLES, **roles}.items() if k not in drop}
    return Choreography(
        name, version=version, completion_events=completion, roles=merged, description=description
    )


checkout = blueprint()


def kinds(diff: ReleaseDiff) -> list[tuple[str, str]]:
    return [(change.level, change.kind) for change in diff.changes]


# ----------------------------------------------------------------------
# The compatibility classes
# ----------------------------------------------------------------------

#: Each change of *checkout*, the version that declares it, and its (class, kind).
CLASSIFIED = {
    "description": (blueprint("1.2.1", description="v"), [("patch", "description_changed")]),
    "role description": (
        blueprint(
            "1.2.1",
            inventory=Role(
                handles={"order.created": {"stock.reserved"}},
                compensates={"order.created"},
                description="reserves stock",
            ),
        ),
        [("patch", "description_changed")],
    ),
    "a join": (
        blueprint(
            "2.0.0",
            orders=Role(
                emits={"order.created"},
                handles={
                    "payment.done": {"order.completed"},
                    "stock.reserved": {"order.completed"},
                },
                joins=[{"payment.done", "stock.reserved"}],
            ),
        ),
        [("major", "join_added"), ("minor", "handler_added")],
    ),
    "new role": (
        blueprint("1.3.0", audit=Role(handles={"order.created": set()})),
        [("minor", "role_added")],
    ),
    "new handler of an existing event": (
        blueprint(
            "1.3.0",
            orders=Role(
                emits={"order.created"},
                handles={"payment.done": {"order.completed"}, "stock.reserved": set()},
            ),
        ),
        [("minor", "handler_added")],
    ),
    "new event emitted": (
        blueprint(
            "1.3.0",
            payments=Role(
                handles={"stock.reserved": {"payment.done", "payment.slow"}},
                pivots={"stock.reserved"},
            ),
            audit=Role(handles={"payment.slow": set()}),
        ),
        [
            ("minor", "role_added"),
            ("minor", "event_added"),
            ("minor", "emission_added"),
        ],
    ),
    "new entry point": (
        blueprint(
            "1.3.0",
            orders=Role(
                emits={"order.created", "order.imported"},
                handles={"payment.done": {"order.completed"}},
            ),
            inventory=Role(
                handles={"order.created": {"stock.reserved"}, "order.imported": {"stock.reserved"}},
                compensates={"order.created"},
            ),
        ),
        [
            ("minor", "event_added"),
            ("minor", "handler_added"),
            ("minor", "entry_point_added"),
        ],
    ),
    "rename with formerly": (
        blueprint(
            "1.3.0",
            drop=("payments",),
            billing=Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                formerly=["payments"],
            ),
        ),
        [("minor", "role_renamed")],
    ),
    "new former name": (
        blueprint(
            "1.3.0",
            payments=Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                formerly=["billing"],
            ),
        ),
        [("minor", "formerly_added")],
    ),
    "rename without formerly": (
        blueprint(
            "2.0.0",
            drop=("payments",),
            billing=Role(handles={"stock.reserved": {"payment.done"}}, pivots={"stock.reserved"}),
        ),
        [("major", "role_removed"), ("minor", "role_added")],
    ),
    "completion events": (
        blueprint(
            "2.0.0",
            completion=frozenset({"payment.done"}),
            orders=Role(emits={"order.created"}, handles={"payment.done": set()}),
        ),
        [
            ("major", "completion_changed"),
            ("major", "event_removed"),
            ("major", "emission_removed"),
        ],
    ),
    "event removed": (
        blueprint(
            "2.0.0",
            orders=Role(emits={"order.created"}),
            payments=Role(
                handles={"stock.reserved": {"order.completed"}}, pivots={"stock.reserved"}
            ),
        ),
        [
            ("major", "event_removed"),
            ("major", "handler_removed"),
            ("major", "emission_removed"),
            ("minor", "emission_added"),
        ],
    ),
    "compensation added": (
        blueprint(
            "2.0.0",
            orders=Role(
                emits={"order.created"},
                handles={"payment.done": {"order.completed"}},
                compensates={"payment.done"},
            ),
        ),
        [("major", "compensation_added")],
    ),
    "compensation removed": (
        blueprint("2.0.0", inventory=Role(handles={"order.created": {"stock.reserved"}})),
        [("major", "compensation_removed")],
    ),
    "pivot added": (
        blueprint(
            "2.0.0",
            orders=Role(
                emits={"order.created"},
                handles={"payment.done": {"order.completed"}},
                pivots={"payment.done"},
            ),
        ),
        [("major", "pivot_added")],
    ),
    "pivot removed": (
        blueprint("2.0.0", payments=Role(handles={"stock.reserved": {"payment.done"}})),
        [("major", "pivot_removed")],
    ),
}


class TestClasses:
    @pytest.mark.parametrize("case", sorted(CLASSIFIED))
    def test_each_change_is_classed_and_its_version_declares_it(self, case):
        current, expected = CLASSIFIED[case]
        diff = current.release_diff(checkout)
        assert kinds(diff) == expected
        assert diff.required == expected[0][0]
        assert diff.declared == diff.required
        assert diff.ok, diff.problems
        current.check_release(checkout)

    @pytest.mark.parametrize(
        "case", sorted(c for c, (_, found) in CLASSIFIED.items() if found[0][0] != "patch")
    )
    def test_the_same_change_under_a_patch_bump_fails(self, case):
        current, expected = CLASSIFIED[case]
        under = Choreography.from_dict({**current.to_dict(), "version": "1.2.1"})
        with pytest.raises(ChoreographyReleaseError) as raised:
            under.check_release(checkout)
        assert raised.value.diff.required == expected[0][0]
        assert raised.value.diff.declared == "patch"
        assert f"has a {expected[0][0]} change" in str(raised.value)

    def test_removing_a_former_name_is_major(self):
        renamed = CLASSIFIED["rename with formerly"][0]
        done = blueprint(
            "1.4.0",
            drop=("payments",),
            billing=Role(handles={"stock.reserved": {"payment.done"}}, pivots={"stock.reserved"}),
        )
        diff = done.release_diff(renamed)
        assert kinds(diff) == [("major", "formerly_removed")]
        assert diff.changes[0].roles == ("billing",)
        assert "'payments'" in diff.changes[0].message
        with pytest.raises(ChoreographyReleaseError, match="minor release"):
            done.check_release(renamed)

    def test_a_rename_keeps_the_former_names_it_had(self):
        before = blueprint(
            payments=Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                formerly=["billing"],
            )
        )
        dropped = blueprint(
            "1.3.0",
            drop=("payments",),
            charges=Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                formerly=["payments"],
            ),
        )
        assert kinds(dropped.release_diff(before)) == [
            ("major", "formerly_removed"),
            ("minor", "role_renamed"),
        ]

    def test_removing_an_entry_point_is_major(self):
        current = blueprint("2.0.0", orders=Role(handles={"payment.done": {"order.completed"}}))
        assert kinds(current.release_diff(checkout)) == [("major", "entry_point_removed")]

    def test_adding_a_compensation_with_a_new_handler_is_major(self):
        current = blueprint(
            "1.3.0",
            orders=Role(
                emits={"order.created"},
                handles={"payment.done": {"order.completed"}, "stock.reserved": set()},
                compensates={"stock.reserved"},
            ),
        )
        assert kinds(current.release_diff(checkout)) == [
            ("major", "compensation_added"),
            ("minor", "handler_added"),
        ]

    def test_every_kind_has_a_class(self):
        assert set(CHANGE_KINDS.values()) == {"patch", "minor", "major"}
        seen = {kind for _, expected in CLASSIFIED.values() for _, kind in expected}
        # below, and in test_choreography_protocol_joins.py
        others = {"formerly_removed", "entry_point_removed", "join_removed"}
        assert set(CHANGE_KINDS) - seen - others == set()
        change = CLASSIFIED["compensation removed"][0].release_diff(checkout).changes[0]
        assert isinstance(change, ProtocolChange)
        assert change.roles == ("inventory",)
        assert change.events == ("order.created",)
        assert str(change) == "[major] 'inventory': compensation of 'order.created' is removed"


# ----------------------------------------------------------------------
# The release diff
# ----------------------------------------------------------------------


class TestReleaseDiff:
    @pytest.mark.parametrize(
        ("version", "declared"),
        [
            ("1.2.0", None),
            ("1.2.1", "patch"),
            ("1.3.0", "minor"),
            ("1.10.0", "minor"),
            ("2.0.0", "major"),
            ("1.2.0+build.7", None),
        ],
    )
    def test_the_bump_declares_a_class(self, version, declared):
        diff = blueprint(version).release_diff(checkout)
        assert diff.changes == ()
        assert diff.required is None
        assert diff.declared == declared
        assert diff.ok

    def test_declaring_more_than_needed_is_sound(self):
        blueprint("2.0.0", description="v").check_release(checkout)

    def test_a_change_under_the_same_version_is_a_defect(self):
        with pytest.raises(ChoreographyReleaseError, match="the same version, but"):
            blueprint(description="other").check_release(checkout)

    def test_the_version_cannot_go_back(self):
        diff = checkout.release_diff(blueprint("1.3.0"))
        assert diff.problems == ("the version goes back from 1.3.0 to 1.2.0",)
        with pytest.raises(ChoreographyReleaseError, match="goes back"):
            checkout.check_release(blueprint("1.3.0"))

    def test_another_name_is_a_new_choreography(self):
        with pytest.raises(SagaDefinitionError, match="a new name is a new choreography"):
            blueprint("2.0.0", name="checkout-v2").release_diff(checkout)

    def test_a_new_graph_defect_fails_the_release(self):
        dead_end = blueprint(
            "1.3.0",
            payments=Role(
                handles={"stock.reserved": {"payment.done", "payment.slow"}},
                pivots={"stock.reserved"},
            ),
        )
        diff = dead_end.release_diff(checkout)
        assert diff.declared == diff.required == "minor"
        assert [f.rule for f in diff.findings] == ["unhandled"]
        with pytest.raises(ChoreographyReleaseError, match=r"new graph defect \[unhandled\]"):
            dead_end.check_release(checkout)
        fixed = blueprint(
            "1.4.0",
            payments=dead_end.roles["payments"],
            audit=Role(handles={"payment.slow": set()}),
        )
        fixed.check_release(dead_end)

    def test_a_defect_already_released_is_not_reported_again(self):
        previous = blueprint(
            "1.3.0",
            payments=Role(
                handles={"stock.reserved": {"payment.done", "payment.slow"}},
                pivots={"stock.reserved"},
            ),
        )
        current = Choreography.from_dict({**previous.to_dict(), "version": "1.3.1"})
        current = Choreography(
            "checkout",
            version="1.3.1",
            completion_events=current.completion_events,
            roles=current.roles,
            description="docs",
        )
        assert previous.check_graph()
        current.check_release(previous)

    def test_external_events_reach_both_graphs(self):
        previous = blueprint(orders=Role(handles={"payment.done": {"order.completed"}}))
        assert previous.check_graph()  # no entry point without the external event
        current = blueprint("1.2.1", description="v", orders=previous.roles["orders"])
        current.check_release(previous)  # the same defect, so not new
        assert not current.release_diff(previous, external_events={"order.created"}).findings

    def test_the_report_lists_changes_then_problems(self):
        diff = CLASSIFIED["rename without formerly"][0].release_diff(checkout)
        assert str(diff).splitlines() == [
            "choreography 'checkout' 1.2.0 -> 2.0.0:",
            "- [major] role 'payments' is removed (a rename declares the old name in formerly)",
            "- [minor] role 'billing' is added",
        ]
        assert str(checkout.release_diff(checkout)).splitlines()[1] == "- no protocol change"


# ----------------------------------------------------------------------
# The stamp
# ----------------------------------------------------------------------


def stamp_major(participant: str, source: str, major: int) -> float:
    labels = {"participant": participant, "source": source, "major": str(major)}
    return REGISTRY.get_sample_value("sagaz_choreography_version_mismatch_total", labels) or 0


@pytest.fixture(autouse=True)
def fresh_reports(monkeypatch):
    monkeypatch.setattr(_stamp, "_REPORTED", set())


async def emit(event: Event, me: ChoreographedSaga, event_type: str) -> None:
    await me.emit(event_type)


def participants(fail: str | None = None) -> dict[str, ChoreographedSaga]:
    def step(handled: str, emitted: str) -> Any:
        async def handler(event: Event, me: ChoreographedSaga) -> None:
            if handled == fail:
                msg = "boom"
                raise RuntimeError(msg)
            await me.emit(emitted)

        return handler

    async def undo(event: Event, me: ChoreographedSaga) -> None:
        return None

    return {
        "orders": ChoreographedSaga(name="orders").on(
            "payment.done", step("payment.done", "order.completed")
        ),
        "inventory": ChoreographedSaga(name="inventory").on(
            "order.created", step("order.created", "stock.reserved"), undo
        ),
        "payments": ChoreographedSaga(name="payments").on(
            "stock.reserved", step("stock.reserved", "payment.done"), pivot=True
        ),
    }


def engine(bus: EventBus, choreography: Choreography | None, *names: str, fail=None):
    e = ChoreographyEngine(
        bus, choreography=choreography, default_max_retries=0, retry_backoff_base=0
    )
    made = participants(fail)
    for name in names or tuple(made):
        e.register(made[name])
    return e


class TestStamp:
    def test_a_blueprint_stamps_its_name_and_version(self):
        assert checkout.stamp == "checkout@1.2.0"
        assert blueprint("2.0.0-rc.1", name="a@b").stamp == "a@b@2.0.0-rc.1"
        assert _stamp.parse("a@b@2.0.0-rc.1") == ("a@b", 2)
        for bad in (None, 3, "checkout", "@1.0.0", "checkout@1.0", "checkout@x"):
            assert _stamp.parse(bad) is None

    def test_the_envelope_carries_it_only_when_set(self):
        plain = Event("order.created", {"id": 1}, saga_id="s")
        assert "choreography" not in plain.to_dict()
        assert Event.from_dict(plain.to_dict()).choreography is None
        stamped = _stamp.stamped("checkout@1.2.0", plain)
        assert stamped.to_dict()["choreography"] == "checkout@1.2.0"
        assert Event.from_dict(stamped.to_dict()) == stamped
        assert _stamp.stamped(None, plain) is plain

    def test_the_stamp_is_the_publishers_not_the_causes(self):
        cause = Event("order.created", saga_id="s", choreography="checkout@1.2.0")
        assert Event("stock.reserved", source="inventory").caused_by(cause).choreography is None

    async def test_every_event_an_engine_publishes_is_stamped(self):
        bus = EventBus()
        e = engine(bus, checkout, fail="payment.done")
        await e.start()
        orders = e.get_saga(next(s.saga_id for s in e.registered_sagas if s.name == "orders"))
        assert orders is not None
        begun = await orders.begin("order.created", deadline=timedelta(seconds=30))
        assert begun.choreography == "checkout@1.2.0"
        types = {event.event_type for event in bus.published}
        assert {COMPENSATE, COMPENSATED, PIVOTED, "payment.done"} <= types
        assert {event.choreography for event in bus.published} == {"checkout@1.2.0"}
        await e.stop()

    async def test_an_expired_deadline_is_stamped(self):
        bus = EventBus()
        e = engine(bus, checkout, "orders")
        await e.start()
        (orders,) = e.registered_sagas
        await orders.begin("order.created", deadline=timedelta(seconds=1))
        bus.clear_history()
        assert await e.deadlines.expire(datetime.now(UTC) + timedelta(minutes=1)) == 1
        (request,) = [event for event in bus.published if event.event_type == COMPENSATE]
        assert request.choreography == "checkout@1.2.0"
        await e.stop()

    async def test_without_a_blueprint_nothing_is_stamped(self):
        bus = EventBus()
        e = engine(bus, None, fail="payment.done")
        await e.start()
        orders = next(s for s in e.registered_sagas if s.name == "orders")
        await orders.begin("order.created")
        assert bus.published
        assert {event.choreography for event in bus.published} == {None}
        await e.stop()


class TestMixedVersions:
    async def run(self, *, inventory: Choreography, caplog) -> tuple[EventBus, list[str]]:
        bus = EventBus()
        tracker = ChoreographyTracker(bus, choreography=checkout)
        await tracker.start()
        first = engine(bus, checkout, "orders", "payments")
        second = engine(bus, inventory, "inventory")
        for e in (first, second):
            await e.start()
        orders = next(s for s in first.registered_sagas if s.name == "orders")
        with caplog.at_level(logging.WARNING, logger="sagaz.choreography"):
            begun = await orders.begin("order.created")
            await orders.begin("order.created")
        status = await tracker.status(begun.saga_id or "")
        assert status is not None
        assert status.status == "completed"
        for e in (first, second):
            await e.stop()
        return bus, [r.getMessage() for r in caplog.records if "another major" in r.getMessage()]

    async def test_a_minor_difference_is_a_normal_rollout(self, caplog):
        bus, warned = await self.run(inventory=blueprint("1.3.0"), caplog=caplog)
        assert warned == []
        stamps = {
            e.source: e.choreography for e in bus.published if e.event_type == "stock.reserved"
        }
        assert stamps == {"inventory": "checkout@1.3.0"}

    async def test_another_major_is_reported_once_per_producer_and_handled(self, caplog):
        before = stamp_major("payments", "inventory", 2), stamp_major("inventory", "orders", 1)
        _, warned = await self.run(inventory=blueprint("2.0.0"), caplog=caplog)
        assert stamp_major("payments", "inventory", 2) == before[0] + 2  # two transactions
        assert stamp_major("inventory", "orders", 1) > before[1]
        assert len(warned) == len(set(warned)) == 3  # orders, payments -> inventory; back
        assert any("payments (checkout@1.2.0) received 'stock.reserved'" in w for w in warned)

    async def test_another_choreography_is_not_compared(self, caplog):
        other = blueprint("2.0.0", name="checkout-v2")
        _, warned = await self.run(inventory=other, caplog=caplog)
        assert warned == []

    def test_an_unstamped_or_foreign_event_is_not_a_mismatch(self):
        own = "checkout@1.2.0"
        assert not _stamp.mismatch("p", own, Event("x"))
        assert not _stamp.mismatch("p", own, Event("x", choreography="garbage"))
        assert not _stamp.mismatch("p", None, Event("x", choreography="checkout@2.0.0"))
        assert _stamp.mismatch("p", own, Event("x", choreography="checkout@2.0.0"))


# ----------------------------------------------------------------------
# completion_events= deprecated in favour of the blueprint
# ----------------------------------------------------------------------


class TestCompletionEventsDeprecated:
    @pytest.mark.parametrize("owner", [ChoreographyEngine, ChoreographyTracker])
    def test_giving_them_warns(self, owner):
        with pytest.warns(DeprecationWarning, match=rf"{owner.__name__}\(completion_events=") as w:
            owner(EventBus(), completion_events=["order.completed"])
        assert w[0].filename == __file__  # it points at the caller

    @pytest.mark.parametrize("owner", [ChoreographyEngine, ChoreographyTracker])
    def test_the_blueprint_alone_does_not(self, owner):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            built = owner(EventBus(), choreography=checkout)
            owner(EventBus())
        assert built.choreography is checkout
        assert built._completion_events == checkout.completion_events

    def test_the_tracker_refuses_other_completion_events(self):
        with (
            pytest.warns(DeprecationWarning, match="deprecated"),
            pytest.raises(SagaDefinitionError, match="differ from those of choreography"),
        ):
            ChoreographyTracker(EventBus(), choreography=checkout, completion_events=["x"])

    def test_the_tracker_checks_its_blueprint(self):
        with pytest.raises(SagaDefinitionError, match="choreography"):
            ChoreographyTracker(EventBus(), choreography="checkout")  # type: ignore[arg-type]

    @pytest.mark.filterwarnings("ignore::DeprecationWarning")
    async def test_both_ways_end_a_transaction_alike(self):
        """Compatibility: the deprecated settings still work as before, until 3.0."""
        ended = []
        for settings in ({"choreography": checkout}, {"completion_events": ["order.completed"]}):
            bus = EventBus()
            tracker = ChoreographyTracker(bus, **settings)
            await tracker.start()
            e = ChoreographyEngine(bus, default_max_retries=0, **settings)
            for participant in participants().values():
                e.register(participant)
            await e.start()
            orders = next(s for s in e.registered_sagas if s.name == "orders")
            begun = await orders.begin("order.created")
            status = await tracker.status(begun.saga_id or "")
            assert status is not None
            ended.append(status.status)
            await e.stop()
        assert ended == ["completed", "completed"]
