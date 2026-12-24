"""sagaz.Saga is the one saga class (#537); the classic imperative saga is gone in 3.0 (#544)."""

from __future__ import annotations

import importlib

import pytest

import sagaz
from sagaz.core.decorators import Saga as DeclarativeSaga


def test_sagaz_saga_is_the_declarative_class():
    assert sagaz.Saga is DeclarativeSaga


def test_the_classic_saga_package_is_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("sagaz.core.saga")
    assert not hasattr(sagaz, "SagaStep")


def test_the_orchestrator_runs_only_sagaz_saga():
    from sagaz.core.execution.orchestrator import SagaOrchestrator

    assert not hasattr(SagaOrchestrator, "execute_saga")
