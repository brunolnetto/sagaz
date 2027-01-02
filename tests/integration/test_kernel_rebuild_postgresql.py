"""The kernel shell's run rebuilt from a PostgreSQL saga log (ADR-046 section 10, #1119).

The journal rows go through JSONB and ``timestamptz``: the state must still rebuild field
by field and the commands replay byte for byte. Runs against the PostgreSQL container, or
the server in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

import pytest

from tests.integration.test_choreography_recovery_postgresql import (
    backend,  # noqa: F401 - the fixture
    database_url,  # noqa: F401 - the fixture
)
from tests.unit.kernel_shell.test_rebuild_from_log import _assert_rebuilds, _run

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.mark.parametrize("name", ["timeout_then_retry", "parallel_grace_expires", "deadline"])
async def test_the_postgresql_log_rebuilds_the_shell_state(name, backend, monkeypatch):  # noqa: F811
    log = backend["saga_log"]
    captured = await _run(name, log, monkeypatch)
    await _assert_rebuilds(captured, log)
