# ============================================
# FILE: sagaz/monitoring/prometheus.py
# ============================================

"""
Prometheus metrics integration for Sagaz.

Provides Prometheus-native metrics collection for saga executions,
compatible with the Grafana dashboards.

Quick Start:
    >>> from sagaz.observability.monitoring.prometheus import PrometheusMetrics, start_metrics_server
    >>>
    >>> # Start the metrics server
    >>> start_metrics_server(port=8000)
    >>>
    >>> # Create metrics collector
    >>> metrics = PrometheusMetrics()
    >>>
    >>> # Use with MetricsSagaListener
    >>> from sagaz.core.listeners import MetricsSagaListener
    >>> class OrderSaga(Saga):
    ...     listeners = [MetricsSagaListener(metrics=metrics)]

Requirements:
    pip install prometheus-client
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sagaz.observability._renamed import M, renamed

if TYPE_CHECKING:
    from prometheus_client import CollectorRegistry

    from sagaz.core.types import SagaStatus

# Check if prometheus_client is installed
# mypy reads the imports alone: no ignore is needed with or without the dependency.
if TYPE_CHECKING:
    from prometheus_client import Counter, Gauge, Histogram, start_http_server

    PROMETHEUS_AVAILABLE = True
else:
    try:
        from prometheus_client import Counter, Gauge, Histogram, start_http_server

        PROMETHEUS_AVAILABLE = True
    except ImportError:
        PROMETHEUS_AVAILABLE = False
        Counter = None
        Gauge = None
        Histogram = None
        start_http_server = None


logger = logging.getLogger(__name__)

#: ``PrometheusMetrics``'s default metric name prefix since 2.6.0 (#572).
DEFAULT_PREFIX = "sagaz_saga"
#: The default prefix before 2.6.0, still emitted while ``SAGAZ_METRICS_OLD_NAMES`` is on.
OLD_DEFAULT_PREFIX = "saga"


class PrometheusMetrics:
    """
    Prometheus-compatible metrics collector for Sagaz.

    Exposes the following metrics:
        - saga_execution_total: Counter of saga executions by name and status
        - saga_compensations_total: Counter of saga compensations
        - saga_execution_duration_seconds: Histogram of saga durations
        - saga_step_duration_seconds: Histogram of step durations
        - saga_active_count: Gauge of currently running sagas
        - saga_step_executions_total: Counter of step outcomes by saga, step and
          status (``succeeded`` / ``failed``), since 2.6.0 (#617)
        - saga_compensation_failures_total: Counter of compensations that still
          raised after their retries, by saga and step, since 2.6.0 (#617)
        - saga_started_total: Counter of saga runs started, by saga (#734)

    (Names are shown with the ``saga`` part of the prefix; the default prefix is
    ``sagaz_saga``.)

    Example:
        >>> from sagaz.observability.monitoring.prometheus import PrometheusMetrics
        >>> from sagaz.core.listeners import MetricsSagaListener
        >>>
        >>> metrics = PrometheusMetrics()
        >>>
        >>> class OrderSaga(Saga):
        ...     listeners = [MetricsSagaListener(metrics=metrics)]
    """

    def __init__(
        self, prefix: str = DEFAULT_PREFIX, registry: "CollectorRegistry | None" = None
    ) -> None:
        """
        Initialize Prometheus metrics.

        Args:
            prefix: Metric name prefix (default: ``"sagaz_saga"``; it was ``"saga"`` before
                2.6.0). With the default prefix the metrics are also recorded under their
                old ``saga_*`` names while ``SAGAZ_METRICS_OLD_NAMES`` is on (#572).
            registry: The ``prometheus_client`` registry to register the metrics in
                (default: the global ``REGISTRY``). Give each instance its own
                ``CollectorRegistry`` in tests, or use a distinct ``prefix``: two
                instances in one registry raise ``Duplicated timeseries``.
        """
        if not PROMETHEUS_AVAILABLE:
            logger.warning(
                "prometheus-client not installed. Metrics will not be collected. "
                "Install with: pip install prometheus-client"
            )
            self._enabled = False
            return

        self._enabled = True
        self._prefix = prefix
        if registry is None:
            # prometheus_client registers nowhere when given registry=None (#876)
            from prometheus_client import REGISTRY

            registry = REGISTRY

        def metric(metric_class: Callable[..., M], suffix: str, *args: Any, **kwargs: Any) -> M:
            name = f"{prefix}_{suffix}"
            if prefix == DEFAULT_PREFIX:
                return renamed(
                    metric_class, name, f"{OLD_DEFAULT_PREFIX}_{suffix}", *args, **kwargs
                )
            return metric_class(name, *args, **kwargs)

        # Total saga executions by status
        self._execution_total = metric(
            Counter,
            "execution_total",
            "Total saga executions",
            ["saga_name", "status"],
            registry=registry,
        )

        # Total compensations triggered
        self._compensations_total = metric(
            Counter,
            "compensations_total",
            "Total saga compensations triggered",
            ["saga_name"],
            registry=registry,
        )

        # Saga execution duration
        self._execution_duration = metric(
            Histogram,
            "execution_duration_seconds",
            "Saga execution duration in seconds",
            ["saga_name"],
            buckets=[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0],
            registry=registry,
        )

        # Step execution duration
        self._step_duration = metric(
            Histogram,
            "step_duration_seconds",
            "Saga step execution duration in seconds",
            ["saga_name", "step_name"],
            buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0],
            registry=registry,
        )

        # Currently active sagas
        self._active_count = metric(
            Gauge,
            "active_count",
            "Number of currently running sagas",
            ["saga_name"],
            registry=registry,
        )

        # Added in 2.6.0 (#617), so they have no pre-2.6.0 name to keep.
        self._step_executions = Counter(
            f"{prefix}_step_executions_total",
            "Saga step executions by outcome (succeeded or failed after its retries)",
            ["saga_name", "step_name", "status"],
            registry=registry,
        )
        self._compensation_failures = Counter(
            f"{prefix}_compensation_failures_total",
            "Saga step compensations that still raised after their retries",
            ["saga_name", "step_name"],
            registry=registry,
        )
        # Added after 2.6.0 (#734): a rate of starts, which the active gauge cannot give.
        self._started_total = Counter(
            f"{prefix}_started_total",
            "Saga runs started (once per run; resuming a compensation is not a start)",
            ["saga_name"],
            registry=registry,
        )

    def record_execution(self, saga_name: str, status: "SagaStatus", duration: float) -> None:
        """
        Record a saga execution.

        Called by MetricsSagaListener when a saga completes.

        Args:
            saga_name: Name of the saga
            status: Final status of the saga
            duration: Execution duration in seconds
        """
        if not self._enabled:
            return

        status_str = status.value if hasattr(status, "value") else str(status)
        self._execution_total.labels(saga_name=saga_name, status=status_str).inc()
        self._execution_duration.labels(saga_name=saga_name).observe(duration)

        # Track compensations for sagas that undid something
        if status_str in ("failed", "rolled_back", "partially_committed"):
            self._compensations_total.labels(saga_name=saga_name).inc()

    def record_step_duration(self, saga_name: str, step_name: str, duration: float) -> None:
        """
        Record a step execution duration.

        Args:
            saga_name: Name of the saga
            step_name: Name of the step
            duration: Execution duration in seconds
        """
        if not self._enabled:
            return

        self._step_duration.labels(saga_name=saga_name, step_name=step_name).observe(duration)

    def record_step(self, saga_name: str, step_name: str, status: str) -> None:
        """Record a step's outcome: ``"succeeded"``, or ``"failed"`` after its retries."""
        if not self._enabled:
            return

        self._step_executions.labels(saga_name=saga_name, step_name=step_name, status=status).inc()

    def record_compensation_failure(self, saga_name: str, step_name: str) -> None:
        """Record a compensation that still raised after its retries."""
        if not self._enabled:
            return

        self._compensation_failures.labels(saga_name=saga_name, step_name=step_name).inc()

    def saga_started(self, saga_name: str) -> None:
        """
        Record that a saga has started: the active gauge and the started counter.

        Args:
            saga_name: Name of the saga
        """
        if not self._enabled:
            return

        self._active_count.labels(saga_name=saga_name).inc()
        self._started_total.labels(saga_name=saga_name).inc()

    def saga_finished(self, saga_name: str) -> None:
        """
        Record that a saga has finished.

        Args:
            saga_name: Name of the saga
        """
        if not self._enabled:
            return

        self._active_count.labels(saga_name=saga_name).dec()


def start_metrics_server(port: int = 8000, addr: str = "0.0.0.0") -> None:  # nosec B104 - container default; pass addr="127.0.0.1" to keep it local
    """
    Start a Prometheus HTTP metrics server.

    Args:
        port: Port to listen on (default: 8000)
        addr: Address to bind to. The default, 0.0.0.0, serves every interface so that
            Prometheus can scrape a container; use "127.0.0.1" outside one to keep the
            metrics local.

    Example:
        >>> from sagaz.observability.monitoring.prometheus import start_metrics_server
        >>> start_metrics_server(port=8000)
        >>> # Metrics available at http://localhost:8000/metrics
    """
    if not PROMETHEUS_AVAILABLE:
        logger.error(
            "Cannot start metrics server: prometheus-client not installed. "
            "Install with: pip install prometheus-client"
        )
        return

    start_http_server(port, addr)
    logger.info(f"Prometheus metrics server started on port {port}")


def is_prometheus_available() -> bool:
    """Check if prometheus-client is installed."""
    return PROMETHEUS_AVAILABLE
