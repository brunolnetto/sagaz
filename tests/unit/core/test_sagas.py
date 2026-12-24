"""
Tests for saga pattern core functionality.

Includes:
1. SagaMetrics tests
2. Failure strategy tests (FAIL_FAST, WAIT_ALL, FAIL_FAST_WITH_GRACE)
"""

import asyncio
from datetime import UTC
from unittest.mock import MagicMock

import pytest

from sagaz import ParallelFailureStrategy, SagaStatus
from sagaz.observability.monitoring.metrics import SagaMetrics


class TestSagaMetrics:
    """Test SagaMetrics"""

    def test_metrics_initialization(self):
        """Test metrics initialize correctly"""
        metrics = SagaMetrics()

        assert metrics.metrics["total_executed"] == 0
        assert metrics.metrics["total_successful"] == 0
        assert metrics.metrics["total_failed"] == 0

    def test_record_successful_execution(self):
        """Test recording successful execution"""
        metrics = SagaMetrics()

        metrics.record_execution("TestSaga", SagaStatus.COMPLETED, 1.5)

        assert metrics.metrics["total_executed"] == 1
        assert metrics.metrics["total_successful"] == 1
        assert metrics.metrics["average_execution_time"] == 1.5

    def test_record_failed_execution(self):
        """Test recording failed execution"""
        metrics = SagaMetrics()

        metrics.record_execution("TestSaga", SagaStatus.FAILED, 0.5)

        assert metrics.metrics["total_executed"] == 1
        assert metrics.metrics["total_failed"] == 1

    def test_record_rolled_back_execution(self):
        """Test recording rolled back execution"""
        metrics = SagaMetrics()

        metrics.record_execution("TestSaga", SagaStatus.ROLLED_BACK, 2.0)

        assert metrics.metrics["total_executed"] == 1
        assert metrics.metrics["total_rolled_back"] == 1

    def test_average_execution_time_calculation(self):
        """Test average execution time is calculated correctly"""
        metrics = SagaMetrics()

        metrics.record_execution("Saga1", SagaStatus.COMPLETED, 1.0)
        metrics.record_execution("Saga2", SagaStatus.COMPLETED, 3.0)

        assert metrics.metrics["average_execution_time"] == 2.0

    def test_per_saga_name_tracking(self):
        """Test metrics tracked per saga name"""
        metrics = SagaMetrics()

        metrics.record_execution("OrderSaga", SagaStatus.COMPLETED, 1.0)
        metrics.record_execution("OrderSaga", SagaStatus.COMPLETED, 1.0)
        metrics.record_execution("PaymentSaga", SagaStatus.FAILED, 0.5)

        assert metrics.metrics["by_saga_name"]["OrderSaga"]["count"] == 2
        assert metrics.metrics["by_saga_name"]["OrderSaga"]["success"] == 2
        assert metrics.metrics["by_saga_name"]["PaymentSaga"]["failed"] == 1

    def test_get_metrics_includes_success_rate(self):
        """Test get_metrics includes success rate"""
        metrics = SagaMetrics()

        metrics.record_execution("Saga1", SagaStatus.COMPLETED, 1.0)
        metrics.record_execution("Saga2", SagaStatus.COMPLETED, 1.0)
        metrics.record_execution("Saga3", SagaStatus.FAILED, 1.0)

        result = metrics.get_metrics()

        assert "success_rate" in result
        assert result["success_rate"] == "66.67%"


# =============================================================================
# Missing Branch Coverage for core/saga.py
# =============================================================================


# ==========================================================================
# execution/orchestrator.py  – 65
