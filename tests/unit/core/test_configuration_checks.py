"""A configuration is checked when it is built, not when it is first used (#660, #730)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sagaz import ReplayConfig, SagaConfig
from sagaz.core.compliance import ComplianceConfig
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.listeners._notify import Listeners
from sagaz.core.outbox.brokers.base import BrokerConfig
from sagaz.core.outbox.brokers.kafka import KafkaBrokerConfig
from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBrokerConfig
from sagaz.core.outbox.brokers.redis import RedisBrokerConfig
from sagaz.core.outbox.types import OutboxConfig
from sagaz.core.replay._models import SnapshotStrategy
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.interfaces.snapshot import SnapshotStorage
from sagaz.core.storage.transfer._models import TransferConfig, TransferErrorPolicy
from sagaz.core.strategies.fail_fast_grace import FailFastWithGraceStrategy
from sagaz.core.tenant import TenantContext, TenantQuotas, TenantRegistry
from sagaz.testing import ChaosMonkey


def quiet(**settings: object) -> SagaConfig:
    return SagaConfig(metrics=False, logging=False, **settings)


class TestSagaConfig:
    @pytest.mark.parametrize(
        ("settings", "error", "message"),
        [
            ({"failure_strategy": 42}, TypeError, "failure_strategy must be a str"),
            ({"failure_strategy": "WAIT_SOME"}, SagaDefinitionError, "WAIT_SOME"),
            ({"storage": "postgresql://x/y"}, TypeError, "storage must be a SagaStorage"),
            ({"storage": object()}, TypeError, "storage must be a SagaStorage"),
            ({"tenant_registry": {}}, TypeError, "tenant_registry must be a TenantRegistry"),
            ({"replay_config": {"enable_snapshots": True}}, TypeError, "must be a ReplayConfig"),
            ({"storage_layout": "unifed"}, ValueError, "storage_layout must be one of"),
            ({"storage_strategy": "event-sourced"}, ValueError, "storage_strategy must be one"),
            ({"snapshot_threshold": 0}, ValueError, "snapshot_threshold must be an integer > 0"),
            ({"default_timeout": 0}, ValueError, "default_timeout must be a number > 0"),
            ({"default_timeout": "60"}, ValueError, "default_timeout must be a number"),
            ({"default_max_retries": -1}, ValueError, "default_max_retries must be an integer"),
            ({"default_max_retries": True}, ValueError, "default_max_retries must be an integer"),
            ({"failure_grace_period": -1}, ValueError, "failure_grace_period must be a number"),
            ({"listener_timeout": 0}, ValueError, "listener_timeout must be a number > 0"),
            ({"recovery_claim_lease": 0}, ValueError, "recovery_claim_lease must be a number"),
        ],
    )
    def test_an_invalid_setting_is_refused(self, settings, error, message):
        with pytest.raises(error, match=message):
            quiet(**settings)

    def test_valid_settings_and_boundaries_are_accepted(self):
        config = quiet(
            storage=InMemorySagaStorage(),
            tenant_registry=TenantRegistry(),
            default_max_retries=0,
            failure_grace_period=0,
            listener_timeout=None,
            failure_strategy="wait_all",
            storage_layout="legacy",
            snapshot_threshold=1,
        )
        assert config.storage_layout == "classic"
        assert quiet(default_timeout=0.5, storage_strategy="event_sourced").default_timeout == 0.5

    def test_snapshots_need_a_snapshot_storage(self):
        with pytest.raises(ValueError, match="enables snapshots, but snapshot_storage is None"):
            quiet(replay_config=ReplayConfig(enable_snapshots=True))
        quiet(replay_config=ReplayConfig(enable_snapshots=False))
        snapshots = MagicMock(spec=SnapshotStorage)
        quiet(replay_config=ReplayConfig(enable_snapshots=True), snapshot_storage=snapshots)

    def test_a_copy_keeps_working(self):
        config = quiet(default_max_retries=0)
        assert config.with_storage(InMemorySagaStorage()).default_max_retries == 0


class TestReplayConfig:
    def test_a_strategy_may_be_given_by_its_value(self):
        config = ReplayConfig(snapshot_strategy="before_each_step")
        assert config.snapshot_strategy is SnapshotStrategy.BEFORE_EACH_STEP

    @pytest.mark.parametrize(
        ("settings", "message"),
        [
            ({"snapshot_strategy": "before_each_setp"}, "snapshot_strategy must be one of"),
            ({"retention_days": -30}, "retention_days must be an integer > 0"),
            ({"retention_days": 0}, "retention_days must be an integer > 0"),
            ({"compression": "lz4"}, "compression must be one of"),
            ({"max_snapshots_per_saga": 0}, "max_snapshots_per_saga must be an integer > 0"),
        ],
    )
    def test_an_invalid_setting_is_refused(self, settings, message):
        with pytest.raises(ValueError, match=message):
            ReplayConfig(**settings)

    def test_valid_settings_are_accepted(self):
        ReplayConfig(retention_days=1, max_snapshots_per_saga=1)
        ReplayConfig(max_snapshots_per_saga=None)

    @pytest.mark.parametrize("compression", ["zstd", "gzip"])
    def test_compression_is_deprecated_because_nothing_reads_it(self, compression):
        """The snapshot storage compresses, from its own arguments (#955)."""
        with pytest.warns(DeprecationWarning, match="enable_compression"):
            config = ReplayConfig(compression=compression)
        assert config.compression == compression

    def test_no_compression_does_not_warn(self, recwarn):
        ReplayConfig(compression=None)
        assert not [w for w in recwarn if issubclass(w.category, DeprecationWarning)]


class TestOutboxConfig:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("batch_size", 0),
            ("batch_size", 1.5),
            ("poll_interval_seconds", 0),
            ("claim_timeout_seconds", -1),
            ("max_retries", -1),
            ("optimistic_timeout_ms", 0),
            ("archive_after_days", -1),
            ("cdc_sweep_interval_seconds", 0),
            ("cdc_sweep_min_age_seconds", -1),
            ("metrics_poll_interval_seconds", 0),
            ("max_retries", "3"),
        ],
    )
    def test_an_invalid_value_is_refused(self, field, value):
        with pytest.raises(ValueError, match=f"OutboxConfig.{field} must be"):
            OutboxConfig(**{field: value})

    def test_boundaries_are_accepted(self):
        config = OutboxConfig(
            batch_size=1,
            poll_interval_seconds=0.01,
            max_retries=0,
            cdc_sweep_interval_seconds=None,
            cdc_sweep_min_age_seconds=0,
            metrics_poll_interval_seconds=None,
        )
        assert config.max_retries == 0

    def test_archive_after_days_is_deprecated_because_nothing_reads_it(self):
        """Archiving is a storage call with its own cutoff (#962)."""
        with pytest.warns(DeprecationWarning, match="archive_sent_events"):
            config = OutboxConfig(archive_after_days=30)
        assert config.archive_after_days == 30

    def test_no_archive_after_days_does_not_warn(self, recwarn):
        assert OutboxConfig().archive_after_days is None
        assert not [w for w in recwarn if issubclass(w.category, DeprecationWarning)]


class TestBrokerConfigs:
    @pytest.mark.parametrize("cls", [BrokerConfig, KafkaBrokerConfig, RabbitMQBrokerConfig])
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("connection_timeout_seconds", 0),
            ("publish_timeout_seconds", -1),
            ("retry_count", -1),
            ("retry_count", True),
            ("retry_backoff_seconds", "x"),
        ],
    )
    def test_the_common_settings_are_checked(self, cls, field, value):
        with pytest.raises(ValueError, match=f"{cls.__name__}.{field} must be"):
            cls(**{field: value})

    @pytest.mark.parametrize(
        ("cls", "field", "value"),
        [
            (KafkaBrokerConfig, "max_batch_size", 0),
            (KafkaBrokerConfig, "linger_ms", -1),
            (KafkaBrokerConfig, "request_timeout_ms", 0),
            (KafkaBrokerConfig, "bootstrap_servers", ""),
            (RabbitMQBrokerConfig, "prefetch_count", -1),
            (RabbitMQBrokerConfig, "heartbeat", -1),
            (RabbitMQBrokerConfig, "connection_timeout", 0),
            (RabbitMQBrokerConfig, "url", ""),
            (RedisBrokerConfig, "max_stream_length", 0),
            (RedisBrokerConfig, "block_timeout_ms", 0),
            (RedisBrokerConfig, "ssl_cert_reqs", "maybe"),
            (RedisBrokerConfig, "url", ""),
        ],
    )
    def test_their_own_settings_are_checked(self, cls, field, value):
        with pytest.raises(ValueError, match=f"{cls.__name__}.{field} must"):
            cls(**{field: value})

    def test_zero_is_accepted_where_it_means_something(self):
        BrokerConfig(retry_count=0, retry_backoff_seconds=0)
        KafkaBrokerConfig(linger_ms=0)
        RabbitMQBrokerConfig(prefetch_count=0, heartbeat=0)  # AMQP: no limit, no heartbeat
        RedisBrokerConfig(ssl_cert_reqs="none")


class TestOtherConfigurations:
    @pytest.mark.parametrize(
        ("build", "message"),
        [
            (lambda: TenantQuotas(max_retries=True), "max_retries must be an integer >= 0"),
            (lambda: TenantQuotas(max_concurrent_sagas=-3), "max_concurrent_sagas must be"),
            (lambda: TenantQuotas(max_step_duration_seconds=0), "max_step_duration_seconds"),
            (lambda: TransferConfig(batch_size=0), "TransferConfig.batch_size must be"),
            (lambda: TransferConfig(max_retries=-1), "TransferConfig.max_retries must be"),
            (lambda: TransferConfig(retry_delay_seconds=-1), "retry_delay_seconds must be"),
            (lambda: TransferConfig(on_error="ignore"), "TransferConfig.on_error must be"),
            (lambda: ComplianceConfig(retention_days=0), "retention_days must be an integer"),
            (lambda: ChaosMonkey(failure_rate=5), "failure_rate must be a number from 0 to 1"),
            (lambda: ChaosMonkey(timeout_probability=-1), "timeout_probability must be"),
            (lambda: ChaosMonkey(latency_range=(500, 100)), "max_ms must be a number >= 500"),
            (lambda: FailFastWithGraceStrategy(grace_period=-1), "grace_period must be"),
            (lambda: Listeners([], timeout=-1), "listener_timeout must be a number > 0"),
        ],
    )
    def test_an_invalid_value_is_refused(self, build, message):
        with pytest.raises(ValueError, match=message):
            build()

    def test_tenant_quotas_must_be_tenant_quotas(self):
        with pytest.raises(TypeError, match="TenantContext.quotas must be a TenantQuotas"):
            TenantContext("acme", quotas={"max_retries": 1})

    def test_valid_values_and_boundaries_are_accepted(self):
        TenantQuotas(max_concurrent_sagas=0, max_retries=0, max_step_duration_seconds=0.5)
        assert TenantContext.from_dict({"tenant_id": "acme", "quotas": {"max_retries": 2}})
        transfer = TransferConfig(max_retries=0, retry_delay_seconds=0, on_error="abort")
        assert transfer.on_error is TransferErrorPolicy.ABORT
        ChaosMonkey(failure_rate=0, timeout_probability=1, latency_range=(0, 0))
        FailFastWithGraceStrategy(grace_period=0)
        assert Listeners([], timeout=None).timeout is None
