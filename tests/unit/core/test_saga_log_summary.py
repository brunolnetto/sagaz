"""The saga log's summaries for ``SagaStallMonitor`` (#630): memory, SQLite, fakeredis, encrypted.

PostgreSQL and a real Redis run the same scenarios in
``tests/integration/test_saga_log_summary.py``.
"""

from __future__ import annotations

import pytest

from tests.unit.core import _saga_log_summary_scenarios as scenarios
from tests.unit.core.test_saga_log import store

__all__ = ["store"]  # the fixture: every unit backend, and the encrypting wrapper


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_scenario(scenario, store):
    await scenario(store)
