# ============================================
# FILE: tests/test_orchestrator.py
# ============================================

"""
Tests for SagaOrchestrator - managing multiple concurrent sagas
"""

import asyncio

import pytest

from sagaz.core.context import SagaContext
from sagaz.core.execution.orchestrator import SagaOrchestrator
from sagaz.core.types import SagaStatus


class TestSagaOrchestrator:
    """Test SagaOrchestrator functionality"""

    @pytest.fixture
    def orchestrator(self):
        """Create a fresh orchestrator for each test"""
        return SagaOrchestrator()

    @pytest.mark.asyncio
    async def test_orchestrator_initialization(self, orchestrator: SagaOrchestrator):
        """Test orchestrator initializes correctly"""
        assert orchestrator.sagas == {}
        assert orchestrator.logger is not None
        assert hasattr(orchestrator, "verbose")
        assert orchestrator.verbose is False

    @pytest.mark.asyncio
    async def test_count_rolled_back(self, orchestrator: SagaOrchestrator):
        """Test counting rolled back sagas"""
        # Initially should be 0
        rolled_back_count = await orchestrator.count_rolled_back()
        assert rolled_back_count == 0

        # This method exists for completeness even if we don't have rolled back sagas in this test
        stats = await orchestrator.get_statistics()
        assert "rolled_back" in stats

    @pytest.mark.asyncio
    async def test_get_saga_returns_none_for_unknown_id(self, orchestrator: SagaOrchestrator):
        """Test get_saga returns None for unknown saga ID"""
        saga = await orchestrator.get_saga("nonexistent-id")
        assert saga is None

        status = await orchestrator.get_saga_status("nonexistent-id")
        assert status is None


class TestOrchestratorBranches:
    async def test_count_failed(self):
        """65: count_failed() calls count_by_status(FAILED)."""
        from sagaz.core.execution.orchestrator import SagaOrchestrator

        orch = SagaOrchestrator()
        count = await orch.count_failed()
        assert count == 0  # No failed sagas


# ==========================================================================
# execution/pivot.py  – 361, 425->422, 457
