"""A name the package exports twice is one type, wherever it is imported from (#692)."""

from __future__ import annotations

import pickle

import pytest

from sagaz import SagaConfig
from sagaz.core.storage import ConcurrencyError as StorageConcurrencyError
from sagaz.core.storage.saga_log import (
    ConcurrencyError,
    Coordination,
    InMemorySagaLogStore,
    LogWrite,
    NotAwaitingRecoveryError,
    StatusChange,
    Transaction,
)
from sagaz.core.strategies import ParallelFailureStrategy as FromStrategies
from sagaz.core.types import ParallelFailureStrategy


def test_both_parallel_failure_strategy_paths_give_one_enum():
    assert FromStrategies is ParallelFailureStrategy
    config = SagaConfig(failure_strategy=FromStrategies.WAIT_ALL)  # it raised TypeError
    assert config.failure_strategy is ParallelFailureStrategy.WAIT_ALL
    assert pickle.loads(pickle.dumps(FromStrategies.FAIL_FAST)) is ParallelFailureStrategy.FAIL_FAST


async def test_the_storage_concurrency_error_catches_a_log_conflict():
    log = InMemorySagaLogStore()
    await log.write(LogWrite(transaction=Transaction("t-1", "order", Coordination.ORCHESTRATED)))
    stale = StatusChange("t-1", "completed", expected_version=7)
    with pytest.raises(StorageConcurrencyError, match="at version 1, expected 7"):
        await log.write(LogWrite(status=stale))


@pytest.mark.parametrize("error_class", [ConcurrencyError, NotAwaitingRecoveryError])
def test_the_log_errors_keep_what_they_were(error_class):
    error = error_class("t-1 is not stopped")
    assert isinstance(error, StorageConcurrencyError)
    assert isinstance(error, RuntimeError)  # what code caught before
    assert str(error) == "t-1 is not stopped"  # no storage details appended
    assert pickle.loads(pickle.dumps(error)).args == ("t-1 is not stopped",)
    assert str(ConcurrencyError()) == "Concurrent modification detected"
