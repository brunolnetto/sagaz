"""Records a saga run's events on the saga log (ADR-041; ADR-033's recorder, #57).

The execution engine creates one :class:`SagaEventRecorder` per saga run and hands it
each lifecycle event. The recorder appends
the event, keeps the run's projection current and, every
``snapshot_threshold`` events, saves that projection as a snapshot.

An append that fails is logged and counted (``outcome="error"``). On a store that is
not authoritative (a test double) the saga goes on. A recorder created with
``required=True`` (the unified saga log, ADR-041) raises
:class:`~sagaz.core.exceptions.SagaPersistenceError` instead: the saga must not go
on, or report success, without its record (#688). Snapshots stay best effort.
"""

from __future__ import annotations

import asyncio
import logging
import warnings
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sagaz.core.events import SagaEvent
from sagaz.core.exceptions import SagaPersistenceError
from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.event_store._base import SagaEventStore, SagaSnapshot
from sagaz.core.storage.event_store._summary import SagaSummaryProjection, load_projection

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore

logger = logging.getLogger(__name__)

#: The values 2.x took for ``storage_strategy``, a setting removed in 3.0.0 (#700).
SNAPSHOT, EVENT_SOURCED = "snapshot", "event_sourced"
#: ``Meta.storage_layout`` (ADR-041): the unified layout, recording on the saga log, is
#: the only one since 3.0.0. The classic layout and its former name are refused.
CLASSIC, UNIFIED = "classic", "unified"
LEGACY = "legacy"
MIGRATION_GUIDE = "docs/releases/migrating-to-3.0.md"


def removed_layout(where: str, layout: object) -> str:
    """The error for a classic layout setting: what to do instead (3.0, Decision 2)."""
    return (
        f"{where}={layout!r} was removed in 3.0.0: the unified saga log is the only layout. "
        "Drop the setting, and copy the classic tables into the log with "
        f"`sagaz migrate unify` before upgrading ({MIGRATION_GUIDE})."
    )


def check_layout(where: str, layout: object) -> None:
    """Refuse any ``storage_layout`` but ``"unified"``, a classic one with its migration."""
    if layout in (CLASSIC, LEGACY):
        raise ValueError(removed_layout(where, layout))
    if layout != UNIFIED:
        msg = f"{where} must be {UNIFIED!r}, got {layout!r}"
        raise ValueError(msg)


def check_removed_settings(
    where: str, strategy: object, event_store: object, *, stacklevel: int = 3
) -> None:
    """Refuse the ADR-033 settings 3.0.0 removed (#700), naming the migration guide.

    ``storage_strategy="snapshot"``, 2.x's default, changed nothing: it is accepted with a
    ``DeprecationWarning``. ``"event_sourced"``, any other value and an ``event_store``
    are refused.
    """
    if event_store is not None:
        msg = (
            f"{where}.event_store was removed in 3.0.0: the unified saga log records every "
            "event, and the ADR-033 view reads it. Drop the setting, and copy the old "
            f"saga_events tables into the log with `sagaz migrate unify` ({MIGRATION_GUIDE})."
        )
        raise ValueError(msg)
    if strategy is None:
        return
    if strategy == SNAPSHOT:
        warnings.warn(
            f"{where}.storage_strategy was removed in 3.0.0 and has no effect: "
            f"drop it ({MIGRATION_GUIDE}).",
            DeprecationWarning,
            stacklevel=stacklevel,
        )
        return
    msg = (
        f"{where}.storage_strategy={strategy!r} was removed in 3.0.0: the unified saga log "
        "records every event, and the ADR-033 view reads it. Drop the setting "
        f"({MIGRATION_GUIDE})."
    )
    raise ValueError(msg)


def normalize_layout(layout: Any) -> Any:
    """``"classic"`` for the classic layout's former name ``"legacy"``; others as given."""
    return CLASSIC if layout == LEGACY else layout


DEFAULT_SNAPSHOT_THRESHOLD = 50

try:
    from prometheus_client import Counter

    EVENT_STORE_EVENTS: Any = Counter(
        "sagaz_event_store_events_total",
        "Saga events appended to the event store",
        ["saga_name", "event_type", "outcome"],
    )
    EVENT_STORE_SNAPSHOTS: Any = Counter(
        "sagaz_event_store_snapshots_total",
        "Snapshots of saga projections written to the event store",
        ["saga_name", "outcome"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    EVENT_STORE_EVENTS = EVENT_STORE_SNAPSHOTS = None


def _count(counter: Any, **labels: str) -> None:
    if counter is not None:
        counter.labels(**labels).inc()


class SagaEventRecorder:
    """Appends one saga run's events and snapshots its projection."""

    def __init__(
        self,
        store: SagaEventStore,
        saga_id: str,
        saga_name: str,
        snapshot_threshold: int = DEFAULT_SNAPSHOT_THRESHOLD,
        *,
        required: bool = False,
    ) -> None:
        if snapshot_threshold < 1:
            msg = f"snapshot_threshold must be at least 1, got {snapshot_threshold}"
            raise ValueError(msg)
        self.store = store
        self.saga_id = saga_id
        self.saga_name = saga_name
        self.snapshot_threshold = snapshot_threshold
        self.required = required
        """Raise :class:`SagaPersistenceError` when an append fails (#688)."""
        self.tenant_id = write_tenant()
        self.projection = SagaSummaryProjection(saga_id)
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        """Load the saga's existing state, so a re-run continues its stream."""
        await self._reload()

    async def _reload(self) -> bool:
        try:
            existing = await load_projection(self.store, self.saga_id)
        except Exception as error:
            logger.warning(f"Could not load the event stream of saga {self.saga_id}: {error}")
            return False
        self.projection = existing or SagaSummaryProjection(self.saga_id)
        return True

    async def record(self, event: SagaEvent) -> SagaEvent | None:
        """Append ``event`` (stamped with this run's saga and tenant).

        Returns the stored event, or ``None`` when the append failed.

        Raises:
            SagaPersistenceError: the append failed and the recorder is ``required``.
        """
        event = replace(
            event, saga_id=self.saga_id, saga_name=self.saga_name, tenant_id=self.tenant_id
        )
        async with self._lock:
            try:
                stored = await self.store.append(event)
            except Exception as error:
                logger.warning(
                    f"Could not record {event.event_type} for saga {self.saga_id}: {error}"
                )
                _count(
                    EVENT_STORE_EVENTS,
                    saga_name=self.saga_name,
                    event_type=event.event_type,
                    outcome="error",
                )
                if self.required:
                    raise SagaPersistenceError(
                        self.saga_id, f"record {event.event_type}", error
                    ) from error
                return None
            _count(
                EVENT_STORE_EVENTS,
                saga_name=self.saga_name,
                event_type=event.event_type,
                outcome="appended",
            )
            await self._project(stored)
        return stored

    async def _project(self, stored: SagaEvent) -> None:
        before = self.projection.last_sequence
        # Another writer (or a failed load) left a gap: rebuild from the store.
        if stored.sequence != before + 1 and not await self._reload():
            return
        self.projection.apply(stored)
        # Snapshot whenever the stream crosses a multiple of the threshold.
        threshold = self.snapshot_threshold
        if self.projection.last_sequence // threshold > before // threshold:
            await self._snapshot()

    async def _snapshot(self) -> None:
        snapshot = SagaSnapshot(
            self.saga_id,
            self.projection.last_sequence,
            self.projection.to_dict(),
            self.tenant_id,
        )
        try:
            await self.store.save_snapshot(snapshot)
        except Exception as error:
            logger.warning(f"Could not snapshot saga {self.saga_id}: {error}")
            _count(EVENT_STORE_SNAPSHOTS, saga_name=self.saga_name, outcome="error")
            return
        _count(EVENT_STORE_SNAPSHOTS, saga_name=self.saga_name, outcome="saved")


def recording_required(store: SagaEventStore, config: object) -> bool:
    """Whether a run must stop when ``store`` cannot record one of its events (#688).

    Required on an authoritative store (the unified saga log), unless ``config``
    sets ``tolerate_persistence_errors``; never on a store that is not (a test double).
    """
    if getattr(store, "authoritative", False) is not True:
        return False
    return getattr(config, "tolerate_persistence_errors", False) is not True


def event_sourcing_settings(saga: object) -> tuple[SagaEventStore, int] | None:
    """The saga log store and snapshot threshold ``saga`` records on (ADR-041).

    Read from the saga class's ``Meta``, falling back to the saga's ``SagaConfig``: the
    unified saga log given by ``saga_log`` (a store or a URL), as ``participant``; without
    one, the config's own in-memory log. A classic ``storage_layout`` and the removed
    ``storage_strategy`` and ``event_store`` settings are refused with what to do
    instead (3.0).
    """
    meta = getattr(type(saga), "Meta", None)
    config = getattr(saga, "_config", None)

    def setting(name: str, default: Any = None) -> Any:
        value = getattr(meta, name, None)
        return value if value is not None else getattr(config, name, default)

    threshold = setting("snapshot_threshold", DEFAULT_SNAPSHOT_THRESHOLD)
    layout = setting("storage_layout", UNIFIED)
    check_layout("storage_layout", layout if isinstance(layout, str) else UNIFIED)
    check_removed_settings(
        "Meta", getattr(meta, "storage_strategy", None), getattr(meta, "event_store", None)
    )
    from sagaz.core.config import SagaConfig
    from sagaz.core.outbox.publication import Publication
    from sagaz.core.storage.saga_log import SagaLogStore

    real = isinstance(config, SagaConfig)
    saga_log = setting("saga_log")
    if not isinstance(saga_log, str | SagaLogStore):
        # Without one, the config's own in-memory log. A duck-typed config (a mock)
        # that names none has no log: the saga records nothing.
        saga_log = config.default_saga_log if isinstance(config, SagaConfig) else None
        if saga_log is None:
            return None
    publication = setting("publish")
    if not real and not isinstance(publication, Publication):
        publication = None
    store = _unified_store(saga_log, setting("participant"), publication)
    return store, int(threshold)


_logs_by_url: dict[str, SagaLogStore] = {}


def shared_saga_log(url: str) -> SagaLogStore:
    """The saga log store of *url*, one per process: the one sagas configured by URL use."""
    from sagaz.core.storage.saga_log import create_saga_log_store

    if url not in _logs_by_url:
        _logs_by_url[url] = create_saga_log_store(url)
    return _logs_by_url[url]


def _unified_store(
    saga_log: SagaLogStore | str | None, participant: Any, publication: object = None
) -> SagaEventStore:
    """An event store over the unified saga log (ADR-041), for one saga run."""
    from sagaz.core.storage.saga_log import ORCHESTRATOR
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

    if saga_log is None:
        msg = (
            "storage_layout='unified' needs a saga log: set Meta.saga_log or "
            "SagaConfig.saga_log (a SagaLogStore or a URL)"
        )
        raise ValueError(msg)
    if isinstance(saga_log, str):
        saga_log = shared_saga_log(saga_log)
    import sagaz.core._checks as _checks
    from sagaz.core.outbox.publication import Publication

    _checks.instance("publish", publication, Publication, optional=True)
    return SagaLogEventStore(
        saga_log,
        participant if isinstance(participant, str) else ORCHESTRATOR,
        publication=publication if isinstance(publication, Publication) else None,
    )
