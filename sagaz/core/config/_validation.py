"""Checks of the values a ``SagaConfig`` is given (#730).

An invalid setting is refused when the configuration is built, with the field and the
value in the message, not when a saga first runs, saves or reads a tenant.
"""

from __future__ import annotations

from typing import Protocol

import sagaz.core._checks as _checks


class Settings(Protocol):
    """The fields of a ``SagaConfig`` checked here (a protocol: no import cycle)."""

    @property
    def storage(self) -> object: ...
    @property
    def tenant_registry(self) -> object: ...
    @property
    def storage_strategy(self) -> object: ...
    @property
    def storage_layout(self) -> object: ...
    @property
    def snapshot_threshold(self) -> object: ...
    @property
    def default_timeout(self) -> object: ...
    @property
    def default_max_retries(self) -> object: ...
    @property
    def retry_max_delay(self) -> object: ...
    @property
    def compensation_backoff_base(self) -> object: ...
    @property
    def compensation_max_delay(self) -> object: ...
    @property
    def failure_strategy(self) -> object: ...
    @property
    def failure_grace_period(self) -> object: ...
    @property
    def listener_timeout(self) -> object: ...
    @property
    def listener_dispatch(self) -> object: ...
    @property
    def listener_queue_size(self) -> object: ...
    @property
    def listener_drain_timeout(self) -> object: ...
    @property
    def recovery_claim_lease(self) -> object: ...
    @property
    def run_lease(self) -> object: ...
    @property
    def replay_config(self) -> object: ...
    @property
    def snapshot_storage(self) -> object: ...

    @property
    def publish(self) -> object: ...


def check(config: Settings) -> None:
    """Raise ``ValueError`` or ``TypeError`` naming the first invalid field of *config*."""
    _check_components(config)
    _check_storage_choices(config)
    _check_execution(config)
    _check_snapshots(config)


def _check_components(config: Settings) -> None:
    from sagaz.core.storage.interfaces.saga import SagaStorage
    from sagaz.core.tenant._registry import TenantRegistry

    if isinstance(config.storage, str):
        msg = (
            f"SagaConfig.storage must be a SagaStorage, not the string {config.storage!r}: "
            "build one with sagaz.core.storage.create_storage() or a storage class"
        )
        raise TypeError(msg)
    _checks.instance("SagaConfig.storage", config.storage, SagaStorage, optional=True)
    _checks.instance(
        "SagaConfig.tenant_registry", config.tenant_registry, TenantRegistry, optional=True
    )


def _check_storage_choices(config: Settings) -> None:
    from sagaz.core.storage.event_store.recorder import (
        EVENT_SOURCED,
        MIGRATION_GUIDE,
        SNAPSHOT,
        check_layout,
    )

    _checks.one_of(
        "SagaConfig.storage_strategy", config.storage_strategy, (SNAPSHOT, EVENT_SOURCED)
    )
    if config.storage_strategy == EVENT_SOURCED:
        msg = (
            "SagaConfig.storage_strategy='event_sourced' was removed in 3.0.0: the unified "
            f"saga log records every event ({MIGRATION_GUIDE})."
        )
        raise ValueError(msg)
    check_layout("SagaConfig.storage_layout", config.storage_layout)
    _checks.number("SagaConfig.snapshot_threshold", config.snapshot_threshold, integer=True)
    from sagaz.core.outbox.publication import Publication

    _checks.instance("SagaConfig.publish", config.publish, Publication, optional=True)


def _check_execution(config: Settings) -> None:
    from sagaz.core.decorators._parallel import ParallelFailureStrategy, failure_strategy

    _checks.number("SagaConfig.default_timeout", config.default_timeout)
    _checks.number(
        "SagaConfig.default_max_retries", config.default_max_retries, inclusive=True, integer=True
    )
    _checks.instance(
        "SagaConfig.failure_strategy", config.failure_strategy, (str, ParallelFailureStrategy)
    )
    failure_strategy(config.failure_strategy)  # a name that is no strategy fails here
    _checks.number("SagaConfig.failure_grace_period", config.failure_grace_period, inclusive=True)
    _checks.number(
        "SagaConfig.retry_max_delay", config.retry_max_delay, inclusive=True, optional=True
    )
    for setting in ("compensation_backoff_base", "compensation_max_delay"):
        _checks.number(
            f"SagaConfig.{setting}", getattr(config, setting), inclusive=True, optional=True
        )
    _checks.number("SagaConfig.listener_timeout", config.listener_timeout, optional=True)
    _checks.one_of("SagaConfig.listener_dispatch", config.listener_dispatch, ("inline", "queued"))
    _checks.number("SagaConfig.listener_queue_size", config.listener_queue_size, integer=True)
    _checks.number(
        "SagaConfig.listener_drain_timeout",
        config.listener_drain_timeout,
        inclusive=True,
        optional=True,
    )
    _checks.number("SagaConfig.recovery_claim_lease", config.recovery_claim_lease)
    _checks.number("SagaConfig.run_lease", config.run_lease)


def _check_snapshots(config: Settings) -> None:
    from sagaz.core.replay._models import ReplayConfig

    replay = config.replay_config
    _checks.instance("SagaConfig.replay_config", replay, ReplayConfig, optional=True)
    enabled = isinstance(replay, ReplayConfig) and replay.enable_snapshots
    if enabled and config.snapshot_storage is None:
        msg = (
            "SagaConfig.replay_config enables snapshots, but snapshot_storage is None: "
            "give a SnapshotStorage, or set enable_snapshots=False"
        )
        raise ValueError(msg)
