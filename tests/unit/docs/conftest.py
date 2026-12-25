"""Fixtures of the documentation tests."""

from __future__ import annotations

import pytest


@pytest.fixture
def example_redis_url(redis_url: str) -> str:
    """The Redis that a choreography example's services share: db 14 of the test Redis
    (a container, or the server in ``SAGAZ_TEST_REDIS_URL``). Each run has a stream of
    its own (``tests.fastapi_services``)."""
    return f"{redis_url}/14"
