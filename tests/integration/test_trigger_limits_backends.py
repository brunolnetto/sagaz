"""The trigger limits' storage operations on PostgreSQL and Redis containers (#972, #976).

The same contract as ``tests/unit/core/triggers/test_trigger_limits.py``, which runs these
against servers given by ``SAGAZ_TEST_POSTGRES_URL`` / ``SAGAZ_TEST_REDIS_URL`` when set.
"""

from __future__ import annotations

from contextlib import AsyncExitStack

import pytest

from tests.unit.core.triggers.test_trigger_limits import (
    test_a_released_or_expired_slot_is_free_again,
    test_a_renewed_slot_stays_held,
    test_concurrent_takers_get_exactly_the_limit,
    test_reservations_are_spaced_and_bounded,
)

pytestmark = pytest.mark.integration

__all__ = [
    "test_a_released_or_expired_slot_is_free_again",
    "test_a_renewed_slot_stays_held",
    "test_concurrent_takers_get_exactly_the_limit",
    "test_reservations_are_spaced_and_bounded",
]


@pytest.fixture(params=["postgresql", "redis"])
async def two_stores(request):
    """Two storage objects on one server, as two processes would hold."""
    async with AsyncExitStack() as stack:
        if request.param == "postgresql":
            from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

            url = request.getfixturevalue("postgres_connection_string")
            stores = [PostgreSQLSagaStorage(url), PostgreSQLSagaStorage(url)]
        else:
            from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

            url = request.getfixturevalue("redis_url")
            stores = [RedisSagaStorage(url), RedisSagaStorage(url)]
        for store in stores:
            await stack.enter_async_context(store)
        yield stores[0], stores[1]
