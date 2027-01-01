"""``sagaz.kernel._lateness``: the lateness judgement with the instant as input (#749, #1116)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sagaz.kernel import event_due, is_late, processing_due

T0 = datetime(2027, 1, 1, tzinfo=UTC)
DUE = T0 + timedelta(seconds=10)  # the deadline, in event time
UNTIL = DUE + timedelta(seconds=5)  # plus the allowed lateness, on the recording clock


class TestIsLate:
    def test_concluded_and_recorded_in_time(self):
        assert not is_late(T0, T0 + timedelta(seconds=12), DUE, UNTIL)

    def test_concluded_at_the_deadline_is_late(self):
        assert is_late(DUE, DUE, DUE, UNTIL)

    def test_recorded_at_the_end_of_the_allowed_lateness_is_late(self):
        assert is_late(T0, UNTIL, DUE, UNTIL)

    def test_concluded_after_the_deadline_is_late_even_if_recorded_early(self):
        assert is_late(DUE + timedelta(seconds=1), T0, DUE, UNTIL)

    def test_the_same_inputs_give_the_same_answer(self):
        args = (T0 + timedelta(seconds=9), T0 + timedelta(seconds=14), DUE, UNTIL)
        assert {is_late(*args) for _ in range(3)} == {False}


class TestDue:
    def test_processing_time_runs_from_now(self):
        assert processing_due(T0, 30) == T0 + timedelta(seconds=30)

    def test_event_time_runs_from_the_first_event_plus_lateness(self):
        due_at, event_due_at = event_due(T0, 10, timedelta(seconds=5))
        assert event_due_at == DUE
        assert due_at == UNTIL

    def test_event_time_without_lateness(self):
        assert event_due(T0, 10, timedelta(0)) == (DUE, DUE)
