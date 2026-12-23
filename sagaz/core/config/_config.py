"""SagaConfig and the process-wide configuration singleton."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sagaz.core.listeners import SagaListener
    from sagaz.core.outbox.brokers.base import BaseBroker
    from sagaz.core.storage.base import SagaStorage
    from sagaz.core.storage.interfaces.outbox import OutboxStorage

from sagaz.core.config._broker import BrokerConfigManager, EnvLike
from sagaz.core.config._outbox_storage import outbox_listener, outbox_storage_from_file
from sagaz.core.config._sources import section, settings_from_env, settings_from_file
from sagaz.core.config._storage import StorageConfigManager
from sagaz.core.config._validation import check

logger = logging.getLogger("sagaz.core.config")


@dataclass
class SagaConfig:
    """
    Unified configuration for the Saga framework.

    Provides a clean, type-safe way to configure all saga components in one place.
    Values can be actual instances (recommended) or boolean flags for defaults.

    Attributes:
        storage: Saga state storage backend (PostgreSQL, Redis, Memory)
        broker: Message broker for outbox pattern (Kafka, RabbitMQ, Redis, Memory)
        metrics: Enable metrics collection (True/False or MetricsSagaListener instance)
        tracing: Enable distributed tracing (True/False or TracingSagaListener instance)
        logging: Enable saga logging (True/False or LoggingSagaListener instance)
        default_timeout: Default step timeout in seconds
        default_max_retries: Default retry count for failed steps
        failure_strategy: What the other steps of a parallel level do when one fails:
            ``"WAIT_ALL"``, ``"FAIL_FAST"`` or ``"FAIL_FAST_WITH_GRACE"`` (default)
        failure_grace_period: Seconds ``FAIL_FAST_WITH_GRACE`` gives them to finish
        retry_max_delay, compensation_backoff_base, compensation_max_delay: the waits
            between retries (#970); see the fields

    Example:
        >>> config = SagaConfig(storage=PostgreSQLSagaStorage("postgresql://..."))
    """

    # Storage backend - defaults to in-memory
    storage: SagaStorage | None = None

    # Outbox storage - defaults to same as saga storage for transactional guarantees
    outbox_storage: Any | None = None  # OutboxStorage, but avoiding circular import

    # A StorageManager instead of storage + outbox_storage, which are taken from it
    storage_manager: Any | None = None  # StorageManager, avoiding circular import

    # Message broker for outbox pattern (optional)
    broker: BaseBroker | None = None

    # Observability - can be bool or actual listener instance
    metrics: bool | SagaListener = True
    tracing: bool | SagaListener = False
    logging: bool | SagaListener = True

    # Multi-tenancy (ADR-020): resolves tenant ids given to Saga.run(tenant_context=...)
    tenant_registry: Any | None = None  # TenantRegistry, avoiding circular import

    # Event sourcing (ADR-033): defaults for sagas whose Meta does not set them.
    # "event_sourced" records every state change in event_store (a
    # SagaEventStore or a URL such as "postgresql://...").
    storage_strategy: str = "snapshot"
    event_store: Any | None = None  # SagaEventStore | str, avoiding circular import
    snapshot_threshold: int = 50

    # Unified saga log (ADR-041): "unified" records every saga on saga_log (a
    # SagaLogStore or a URL), as participant (the service name). "classic" (the
    # default) keeps a table per concern; its former name "legacy" is accepted (#578).
    storage_layout: str = "classic"
    saga_log: Any | None = None  # SagaLogStore | str
    participant: str | None = None
    publish: Any | None = None  # Publication: events queued with the log write (#702)

    # Multi-region (ADR-034): runs steps declared with region= on that region's
    # workers. A MultiRegionCoordinator, or built from the sagaz.yaml regions block.
    regions: Any | None = None

    default_timeout: float = 60.0
    default_max_retries: int = 3
    # Waits between retries double from a base and never exceed a maximum (#970). Steps
    # start from Saga.retry_backoff_base; compensations from a longer base of their own, so
    # their retries outlast a short outage. None: 30 s, 0.5 s and 30 s. @compensate can set
    # the compensation's two per compensation.
    retry_max_delay: float | None = None
    compensation_backoff_base: float | None = None
    compensation_max_delay: float | None = None
    # What the other steps of a parallel level do when one fails (#567): WAIT_ALL,
    # FAIL_FAST, or FAIL_FAST_WITH_GRACE, which gives them failure_grace_period seconds.
    failure_strategy: str = "FAIL_FAST_WITH_GRACE"
    failure_grace_period: float = 2.0

    # Snapshots for replay and time travel (#544): a ReplayConfig, and the
    # SnapshotStorage its snapshots go to.
    replay_config: Any | None = None
    snapshot_storage: Any | None = None

    # A failure to save the saga state raises SagaPersistenceError (#534); True logs a
    # warning instead and lets the saga go on (the behavior before 2.4).
    tolerate_persistence_errors: bool = False

    # Listeners added to the logging, metrics, tracing and outbox ones (#538). A saga
    # class's ``listeners`` attribute replaces them all instead.
    extra_listeners: list[Any] = field(default_factory=list)

    # Seconds an async listener call may take before it is cancelled, logged and
    # skipped (#633): listeners run on the hot path. None waits as long as it takes.
    listener_timeout: float | None = 5.0
    # "queued": listener calls go through a bounded queue, off the steps' path (#851).
    listener_dispatch: str = "inline"
    listener_queue_size: int = 1000
    listener_drain_timeout: float | None = 10.0

    # Seconds a classic-storage claim on a resume/resolve holds until a takeover (#915).
    recovery_claim_lease: float = 60.0
    # Seconds a running saga's lease holds unrenewed; RecoveryWorker resumes it after (#971).
    run_lease: float = 60.0

    # StateChart phase 2 (ADR-040, #190): imperative sagas run on a chart with one
    # region per step, whose configuration says where every step is. Off by default.
    use_step_statechart: bool = False

    _listeners: list[SagaListener] = field(default_factory=list, repr=False)
    _derived_outbox_storage: Any = field(default=None, repr=False)
    _storage_manager: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Initialize storage and build listeners list."""
        if self.storage_layout == "legacy":  # the classic layout's former name (#578)
            self.storage_layout = "classic"
        check(self)  # an invalid setting fails here, naming the field (#730)
        # Validate: cannot mix storage_manager with storage/outbox_storage
        if self.storage_manager is not None:
            for other in ("storage", "outbox_storage"):
                if getattr(self, other) is not None:
                    msg = (
                        f"Cannot specify both 'storage_manager' and '{other}'. "
                        "Use storage_manager for unified storage, or "
                        "storage/outbox_storage separately."
                    )
                    raise ValueError(msg)
            self.storage, self._storage_manager = StorageConfigManager.setup_from_manager(
                self.storage, self.storage_manager
            )
            # Extract outbox storage from the manager if available
            try:
                self.outbox_storage = self.storage_manager.outbox
            except RuntimeError:
                # Manager not initialized - outbox_storage will be derived later
                self.outbox_storage = None
        else:
            # Default to in-memory storage if not specified
            if self.storage is None:
                from sagaz.core.storage.memory import InMemorySagaStorage

                self.storage = InMemorySagaStorage()
                logger.debug("Using default InMemorySagaStorage")

        # Handle outbox storage derivation
        self._derived_outbox_storage = StorageConfigManager.derive_outbox_storage(
            self.storage, self.broker, self.outbox_storage
        )

        # Build listeners list from config
        self._listeners = self._build_listeners()

    def _build_listeners(self) -> list[SagaListener]:
        """Build listeners list from configuration."""
        from sagaz.core.listeners import (
            LoggingSagaListener,
            MetricsSagaListener,
            SagaListener,
            TracingSagaListener,
        )

        listeners: list[SagaListener] = []

        # Logging
        if isinstance(self.logging, SagaListener):
            listeners.append(self.logging)
        elif self.logging:
            listeners.append(LoggingSagaListener())

        # Metrics
        if isinstance(self.metrics, SagaListener):
            listeners.append(self.metrics)
        elif self.metrics:
            listeners.append(MetricsSagaListener())

        # Tracing
        if isinstance(self.tracing, SagaListener):
            listeners.append(self.tracing)
        elif self.tracing:
            listeners.append(TracingSagaListener())

        # Outbox listener (if broker is configured)
        if self.broker is not None and self._derived_outbox_storage is not None:
            listeners.append(outbox_listener(self._derived_outbox_storage, self.broker))
            logger.debug(
                f"Outbox listener enabled with {type(self._derived_outbox_storage).__name__}"
            )

        # Listeners added alongside the built-in ones (#538).
        listeners.extend(self.extra_listeners)

        return listeners

    @property
    def listeners(self) -> list[SagaListener]:
        """Get configured listeners list."""
        return self._listeners

    def with_storage(self, storage: SagaStorage) -> SagaConfig:
        """Create a new config with different storage (immutable update)."""
        return self._replace(storage=storage)

    def with_broker(
        self, broker: BaseBroker, outbox_storage: OutboxStorage | None = None
    ) -> SagaConfig:
        """Create a new config with different broker (immutable update)."""
        return self._replace(broker=broker, outbox_storage=outbox_storage or self.outbox_storage)

    def _replace(self, **changes: Any) -> SagaConfig:
        """A copy with ``changes``, keeping every other field (#552).

        The copy uses the concrete storage, not the ``storage_manager`` it may have
        come from (a config cannot take both).
        """
        values = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.init and not f.name.startswith("_")
        }
        values["storage_manager"] = None
        values.update(changes)
        return SagaConfig(**values)

    @classmethod
    def _storage_from_env(cls, env: EnvLike) -> object:
        """Construct a storage backend from an env-dict (backward compat helper)."""
        return StorageConfigManager.from_env(env)

    @classmethod
    def _broker_from_env(cls, env: EnvLike) -> object:
        """Construct a broker backend from an env-dict (backward compat helper)."""
        return BrokerConfigManager.from_env(env)

    @classmethod
    def from_env(cls, load_dotenv: bool = True) -> SagaConfig:
        """
        Create configuration from environment variables.

        Environment variables:
            SAGAZ_STORAGE_URL: Storage connection string (auto-detects type)
            SAGAZ_STORAGE_TYPE: Storage type (postgresql, redis, memory)
            SAGAZ_STORAGE_HOST, PORT, DB, USER, PASSWORD: Individual components
            SAGAZ_BROKER_URL: Broker connection string (auto-detects type)
            SAGAZ_BROKER_TYPE: Broker type (kafka, rabbitmq, redis, memory)
            SAGAZ_METRICS (or SAGAZ_METRICS_ENABLED): Enable metrics (true/false)
            SAGAZ_TRACING (or SAGAZ_TRACING_ENABLED): Enable tracing (true/false)
            SAGAZ_LOGGING (or SAGAZ_LOGGING_ENABLED): Enable logging (true/false)
            SAGAZ_DEFAULT_TIMEOUT, SAGAZ_DEFAULT_MAX_RETRIES, SAGAZ_FAILURE_STRATEGY,
            SAGAZ_FAILURE_GRACE_PERIOD, SAGAZ_LISTENER_TIMEOUT,
            SAGAZ_RECOVERY_CLAIM_LEASE: Execution defaults

        A value that cannot be read (``SAGAZ_METRICS=maybe``) raises ``ValueError``
        naming the variable (#730).

        Args:
            load_dotenv: If True, loads .env file before reading variables

        Example:
            >>> import os
            >>> os.environ["SAGAZ_STORAGE_URL"] = "postgresql://localhost/db"
            >>> os.environ["SAGAZ_BROKER_URL"] = "kafka://localhost:9092"
            >>> config = SagaConfig.from_env()
        """
        from sagaz.core.env import get_env

        env = get_env()
        if load_dotenv:
            env.load()

        storage = StorageConfigManager.from_env(env)
        broker = BrokerConfigManager.from_env(env)

        return cls(storage=storage, broker=broker, **settings_from_env(env))

    @classmethod
    def from_file(cls, file_path: str | Path, substitute_env: bool = True) -> SagaConfig:
        """
        Load configuration from a YAML or JSON file.

        Supports environment variable substitution using ${VAR} syntax. A key the file
        format does not know, or a value that cannot be read, raises ``ValueError``
        naming it (#730). Execution defaults go under ``execution:`` (or ``config:``).

        Args:
            file_path: Path to the configuration file (e.g., 'sagaz.yaml')
            substitute_env: If True, substitute environment variables in config

        Example:
            >>> config = SagaConfig.from_file("sagaz.yaml")

            # In sagaz.yaml:
            # storage:
            #   connection:
            #     host: ${SAGAZ_STORAGE_HOST:-localhost}
            #     password: ${SAGAZ_STORAGE_PASSWORD:?Password required}
        """
        import yaml

        from sagaz.core.env import get_env

        path = Path(file_path)
        if not path.exists():
            msg = f"Configuration file not found: {file_path}"
            raise FileNotFoundError(msg)

        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not data:
            return cls()
        if not isinstance(data, dict):
            msg = f"{file_path}: expected a mapping of settings, not {type(data).__name__}"
            raise TypeError(msg)

        # Substitute environment variables in the config
        if substitute_env:
            env = get_env()
            env.load()  # Load .env if exists
            data = env.substitute_dict(data)

        settings = settings_from_file(data)  # an unknown key fails here (#730)
        storage = StorageConfigManager.from_config_dict(dict(section(data, "storage")))
        broker = BrokerConfigManager.from_config_dict(dict(section(data, "broker")))
        regions = None
        if data.get("regions"):
            from sagaz.core.regions._config import coordinator_from_config

            regions = coordinator_from_config(data["regions"])

        outbox_storage = outbox_storage_from_file(data)  # derived from storage when absent
        return cls(
            storage=storage,
            outbox_storage=outbox_storage,
            broker=broker,
            regions=regions,
            **settings,
        )

    # Backward compatibility: delegate to submodule methods
    @staticmethod
    def _parse_storage_url(url: str) -> SagaStorage:
        """Backward compatible: parse storage URL and return storage instance."""
        return StorageConfigManager._parse_storage_url(url)

    @staticmethod
    def _parse_broker_url(url: str) -> BaseBroker:
        """Backward compatible: parse broker URL and return broker instance."""
        return BrokerConfigManager._parse_broker_url(url)

    def _setup_from_manager(self) -> None:
        """Backward compatible: setup from storage manager (instance method)."""
        storage, storage_manager = StorageConfigManager.setup_from_manager(
            self.storage, self.storage_manager
        )
        self.storage = storage
        self._storage_manager = storage_manager


# Global configuration singleton
_global_config: SagaConfig | None = None


def get_config() -> SagaConfig:
    """Get the global saga configuration."""
    global _global_config
    if _global_config is None:
        _global_config = SagaConfig()
    return _global_config


def configure(config: SagaConfig) -> None:
    """Set the global saga configuration."""
    global _global_config
    _global_config = config
    logger.info(f"Saga configured: storage={type(config.storage).__name__}")
