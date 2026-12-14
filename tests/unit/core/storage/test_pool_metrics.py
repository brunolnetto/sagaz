"""``sagaz_db_pool_available`` and ``sagaz_db_pool_max``, read on scrape (#735)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sagaz.core.storage import _pool_metrics
from sagaz.core.storage._pool_metrics import POOLS, track_pool, tracked_pools, untrack_pool

pytest.importorskip("prometheus_client")
from prometheus_client import REGISTRY  # noqa: E402


class FakePool:
    """Answers like an asyncpg pool: ``size`` connections open, ``idle`` of them free."""

    def __init__(self, maximum: int, size: int = 0, idle: int = 0) -> None:
        self.maximum, self.size, self.idle, self.closing = maximum, size, idle, False

    def get_max_size(self) -> int:
        return self.maximum

    def get_size(self) -> int:
        return self.size

    def get_idle_size(self) -> int:
        return self.idle

    def is_closing(self) -> bool:
        return self.closing


FakePool.__module__ = "asyncpg.pool"  # only asyncpg pools are tracked


def gauge(name: str, pool: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"backend": "postgresql", "pool": pool})


@pytest.fixture(autouse=True)
def no_pools(monkeypatch):
    monkeypatch.setattr(_pool_metrics, "_tracked", {})


def test_available_is_max_minus_in_use():
    pool = FakePool(maximum=10, size=4, idle=1)  # 3 in use
    track_pool(pool, "saga")
    assert gauge("sagaz_db_pool_available", "saga") == 7
    assert gauge("sagaz_db_pool_max", "saga") == 10


def test_an_exhausted_pool_reports_zero():
    track_pool(FakePool(maximum=5, size=5, idle=0), "outbox")
    assert gauge("sagaz_db_pool_available", "outbox") == 0


def test_the_gauges_follow_the_pool_on_each_scrape():
    pool = FakePool(maximum=5, size=2, idle=2)
    track_pool(pool, "saga_log")
    assert gauge("sagaz_db_pool_available", "saga_log") == 5
    pool.idle = 0
    assert gauge("sagaz_db_pool_available", "saga_log") == 3


def test_pools_with_the_same_name_add_up():
    track_pool(FakePool(maximum=5, size=1, idle=0), "saga")
    track_pool(FakePool(maximum=10, size=0, idle=0), "saga")
    assert gauge("sagaz_db_pool_available", "saga") == 14
    assert gauge("sagaz_db_pool_max", "saga") == 15


def test_untracking_removes_the_series():
    pool = FakePool(maximum=5)
    track_pool(pool, "snapshot")
    untrack_pool(pool)
    untrack_pool(pool)  # twice, or a pool never tracked: ignored
    assert gauge("sagaz_db_pool_max", "snapshot") is None
    assert tracked_pools() == {}


def test_a_closed_pool_is_dropped_at_the_next_scrape():
    pool = FakePool(maximum=5)
    track_pool(pool, "event_store")
    pool.closing = True
    assert gauge("sagaz_db_pool_max", "event_store") is None
    assert _pool_metrics._tracked == {}  # forgotten, not kept


def test_only_asyncpg_pools_are_tracked():
    track_pool(MagicMock(), "saga")
    assert tracked_pools() == {}


def test_the_pool_name_is_bounded():
    with pytest.raises(ValueError, match="unknown pool name"):
        track_pool(FakePool(maximum=5), "postgresql://user:secret@db/sagaz")
    assert POOLS == ("saga", "outbox", "snapshot", "event_store", "saga_log", "shared")


def test_the_families_exist_with_no_pool():
    names = {family.name for family in REGISTRY.collect()}
    assert {"sagaz_db_pool_available", "sagaz_db_pool_max"} <= names
