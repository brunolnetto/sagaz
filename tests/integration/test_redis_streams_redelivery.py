"""Redis Streams redelivers what a crashed consumer left pending, on a real server (#630).

The scenarios are the unit tests' (fakeredis there). The server is a container, or the
one in ``SAGAZ_TEST_REDIS_URL``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from tests.unit.test_redis_streams_redelivery import SCENARIOS, Setup

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="containers")]


@pytest.fixture
async def setup(request: pytest.FixtureRequest) -> AsyncIterator[Setup]:
    url = os.environ.get("SAGAZ_TEST_REDIS_URL")
    if url is None:
        server = request.getfixturevalue("redis_container")
        url = f"redis://{server.get_container_host_ip()}:{server.get_exposed_port(6379)}"
    result = Setup(url)
    yield result
    await result.close()


async def test_a_restart_under_the_same_consumer_name_handles_what_was_left_pending(
    setup: Setup,
) -> None:
    await SCENARIOS["test_a_restart_under_the_same_consumer_name_handles_what_was_left_pending"](
        setup
    )


async def test_another_consumer_takes_entries_left_idle(setup: Setup) -> None:
    await SCENARIOS["test_another_consumer_takes_entries_left_idle"](setup)


async def test_a_slow_live_consumer_keeps_its_entries(setup: Setup) -> None:
    await SCENARIOS["test_a_slow_live_consumer_keeps_its_entries"](setup)


async def test_an_entry_over_max_deliveries_is_dead_lettered(setup: Setup) -> None:
    await SCENARIOS["test_an_entry_over_max_deliveries_is_dead_lettered"](setup)


async def test_a_redelivered_event_is_handled_once_per_participant(setup: Setup) -> None:
    await SCENARIOS["test_a_redelivered_event_is_handled_once_per_participant"](setup)


async def test_a_redelivery_after_the_delivery_lease_is_handled(setup: Setup) -> None:
    await SCENARIOS["test_a_redelivery_after_the_delivery_lease_is_handled"](setup)
