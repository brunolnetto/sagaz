"""``sagaz.kernel``: backoff arithmetic and retry classification (#970, #973, #1116)."""

from __future__ import annotations

import pytest

from sagaz.kernel import delay, is_permanent, retry_after, wait


class DeclinedError(Exception):
    pass


class FlakyError(Exception):
    def __init__(self, *, retryable: object = True, after: object = None) -> None:
        super().__init__("flaky")
        self.retryable = retryable
        self.retry_after = after


class TestDelay:
    @pytest.mark.parametrize(("attempt", "expected"), [(0, 0.5), (1, 1.0), (3, 4.0)])
    def test_doubles_from_the_base(self, attempt, expected):
        assert delay(0.5, attempt, 30.0) == expected

    def test_never_above_the_cap(self):
        assert delay(1.0, 10, 30.0) == 30.0

    def test_a_huge_attempt_does_not_overflow(self):
        assert delay(0.01, 10_000, 2.0) == 2.0

    def test_always_a_float(self):
        assert isinstance(delay(1, 2, 30), float)


class TestIsPermanent:
    def test_a_permanent_type(self):
        assert is_permanent(DeclinedError(), (DeclinedError,))

    def test_a_subclass_of_a_permanent_type(self):
        class ExpiredError(DeclinedError):
            pass

        assert is_permanent(ExpiredError(), (DeclinedError,))

    def test_retryable_false(self):
        assert is_permanent(FlakyError(retryable=False), ())

    @pytest.mark.parametrize("retryable", [True, 0, None])
    def test_only_false_itself_marks_it(self, retryable):
        assert not is_permanent(FlakyError(retryable=retryable), ())

    def test_any_other_error_is_retried(self):
        assert not is_permanent(RuntimeError(), (DeclinedError,))


class TestRetryAfter:
    @pytest.mark.parametrize(("after", "expected"), [(3, 3.0), (0.5, 0.5), (0, 0.0)])
    def test_a_non_negative_number(self, after, expected):
        assert retry_after(FlakyError(after=after)) == expected

    @pytest.mark.parametrize("after", [None, -1, True, "3"])
    def test_anything_else_is_none(self, after):
        assert retry_after(FlakyError(after=after)) is None

    def test_an_error_without_one(self):
        assert retry_after(RuntimeError()) is None


class TestWait:
    def test_backoff_by_default(self):
        assert wait(2, 0.1, 30.0) == pytest.approx(0.4)

    def test_the_errors_delay_first_capped(self):
        assert wait(0, 0.1, 5.0, after=2.0) == 2.0
        assert wait(0, 0.1, 5.0, after=60.0) == 5.0

    def test_the_slow_phase_after_the_fast_retries(self):
        assert wait(1, 0.1, 30.0, fast_retries=2, slow_interval=10.0) == pytest.approx(0.2)
        assert wait(2, 0.1, 30.0, fast_retries=2, slow_interval=10.0) == 10.0
        assert wait(5, 0.1, 8.0, fast_retries=2, slow_interval=10.0) == 8.0

    def test_the_errors_delay_beats_the_slow_phase(self):
        assert wait(5, 0.1, 30.0, after=1.0, fast_retries=2, slow_interval=10.0) == 1.0
