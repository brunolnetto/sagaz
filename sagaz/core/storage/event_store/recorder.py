"""Records a saga run's events (ADR-033, #57).

The execution engine creates one :class:`SagaEventRecorder` per run of an
event-sourced saga and hands it each lifecycle event. The recorder appends
the event, keeps the run's projection current and, every
``snapshot_threshold`` events, saves that projection as a snapshot.

An append that fails is logged and counted (``outcome="error"``). On an optional
event store (ADR-033) the saga goes on, as with the snapshot storage writes. A
recorder created with ``required=True`` (the unified saga log, ADR-041) raises
:class:`~sagaz.core.exceptions.SagaPersistenceError` instead: the saga must not go
on, or report success, without its record (#688). Snapshots stay best effort.
"""

from __future__ import annotations

import asyncio
import logging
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

#: The default and the opt-in values of ``Meta.storage_strategy``.
SNAPSHOT, EVENT_SOURCED = "snapshot", "event_sourced"
#: The default and the opt-in values of ``Meta.storage_layout`` (ADR-041): the classic
#: layout keeps a table per concern; the unified layout records on the saga log.
CLASSIC, UNIFIED = "classic", "unified"
#: The classic layout's former name, still accepted (#578).
LEGACY = "legacy"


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


_stores_by_url: dict[str, SagaEventStore] = {}


def _as_store(value: SagaEventStore | str) -> SagaEventStore:
    if isinstance(value, str):
        from sagaz.core.storage.event_store._factory import create_event_store

        if value not in _stores_by_url:
            _stores_by_url[value] = create_event_store(value)
        return _stores_by_url[value]
    return value


def recording_required(store: SagaEventStore, config: object) -> bool:
    """Whether a run must stop when ``store`` cannot record one of its events (#688).

    Required on an authoritative store (the unified saga log), unless ``config``
    sets ``tolerate_persistence_errors``; never on an optional ADR-033 event store.
    """
    if getattr(store, "authoritative", False) is not True:
        return False
    return getattr(config, "tolerate_persistence_errors", False) is not True


def event_sourcing_settings(saga: object) -> tuple[SagaEventStore, int] | None:
    """The event store and snapshot threshold of ``saga``, or ``None`` if it records none.

    Read from the saga class's ``Meta``, falling back to the saga's ``SagaConfig``:

    - ``storage_layout = "unified"`` (ADR-041) records on the unified saga log
      given by ``saga_log`` (a store or a URL), as ``participant``;
    - otherwise ``storage_strategy = "event_sourced"`` (ADR-033) records on
      ``event_store`` (a store or a URL).
    """
    meta = getattr(type(saga), "Meta", None)
    config = getattr(saga, "_config", None)

    def setting(name: str, default: Any = None) -> Any:
        value = getattr(meta, name, None)
        return value if value is not None else getattr(config, name, default)

    threshold = setting("snapshot_threshold", DEFAULT_SNAPSHOT_THRESHOLD)
    layout = normalize_layout(setting("storage_layout", CLASSIC))
    publication = setting("publish")
    if layout == UNIFIED:
        store = _unified_store(setting("saga_log"), setting("participant"), publication)
        return store, int(threshold)
    from sagaz.core.outbox.publication import Publication

    if isinstance(publication, Publication):  # duck-typed configs (mocks) carry no policy
        msg = (
            "publish needs storage_layout='unified', which queues the messages in the saga "
            "log's transaction (#702); in the classic layout, OutboxSagaListener publishes "
            "them, not atomically with the saga's state"
        )
        raise ValueError(msg)
    if isinstance(layout, str) and layout != CLASSIC:
        msg = f"storage_layout must be {CLASSIC!r} or {UNIFIED!r}, got {layout!r}"
        raise ValueError(msg)

    strategy = setting("storage_strategy", SNAPSHOT)
    # Duck-typed configs (or mocks) without the setting keep the default.
    if not isinstance(strategy, str) or strategy == SNAPSHOT:
        return None
    if strategy != EVENT_SOURCED:
        msg = f"storage_strategy must be {SNAPSHOT!r} or {EVENT_SOURCED!r}, got {strategy!r}"
        raise ValueError(msg)
    store = setting("event_store")
    if store is None:
        msg = (
            "storage_strategy='event_sourced' needs an event store: set Meta.event_store "
            "or SagaConfig.event_store (a SagaEventStore or a URL)"
        )
        raise ValueError(msg)
    return _as_store(store), int(threshold)


_logs_by_url: dict[str, SagaLogStore] = {}


def _unified_store(
    saga_log: SagaLogStore | str | None, participant: Any, publication: object = None
) -> SagaEventStore:
    """An event store over the unified saga log (ADR-041), for one saga run."""
    from sagaz.core.storage.saga_log import ORCHESTRATOR, create_saga_log_store
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

    if saga_log is None:
        msg = (
            "storage_layout='unified' needs a saga log: set Meta.saga_log or "
            "SagaConfig.saga_log (a SagaLogStore or a URL)"
        )
        raise ValueError(msg)
    if isinstance(saga_log, str):
        if saga_log not in _logs_by_url:
            _logs_by_url[saga_log] = create_saga_log_store(saga_log)
        saga_log = _logs_by_url[saga_log]
    import sagaz.core._checks as _checks
    from sagaz.core.outbox.publication import Publication

    _checks.instance("publish", publication, Publication, optional=True)
    return SagaLogEventStore(
        saga_log,
        participant if isinstance(participant, str) else ORCHESTRATOR,
        publication=publication if isinstance(publication, Publication) else None,
    )
