"""A worker that finds sagas whose process died and finishes them (#971).

When a process dies while a saga runs or compensates, the saga stays ``executing`` or
``compensating``, its effects in place. A :class:`RecoveryWorker`, run like the outbox
worker, finds such sagas and resumes them without a person:

1. It lists the sagas stored ``executing`` or ``compensating`` whose saga class it was
   given (``RecoveryWorker([OrderSaga, ...])``): from the unified saga log a class
   records on (``storage_layout = "unified"``), or else from ``SagaConfig.storage``.
2. It takes each one's run lease (``saga-run:<id>``). The process running a saga holds
   that lease and renews it, so a slow saga is never taken; the lease only frees once
   its process stopped renewing it for ``SagaConfig.run_lease`` seconds. Two workers
   never take the same saga. Leases live in ``SagaConfig.storage`` in either layout.
3. It resumes the saga in its tenant: a forward resume that a stop interrupted goes on
   (``continue_resumed``); any other run is compensated (``resume_compensation``, which
   needs ``use_step_statechart=True``). A step that was running when the process died
   is left in doubt and reported, unless its compensation covers a start
   (``@compensate(when="started")``, #968), which undoes it.

Sagas in ``forward_recovery`` are not listed: they wait for a person. Without a
``SagaConfig.storage`` that has the lease operations, running sagas are left alone,
since a worker could not tell a dead process.

Example::

    worker = RecoveryWorker([OrderSaga], config=config)
    await worker.run()  # every 30 s, until worker.stop()
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core._recovery_runs import Runs, runs_of
from sagaz.core.config import SagaConfig, get_config
from sagaz.core.decorators._run_lease import DEFAULT_RUN_LEASE, RunLease
from sagaz.core.logger import get_logger
from sagaz.core.tenant import system_scope, tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.storage.interfaces import SagaStorage

logger = get_logger(__name__)

#: What the worker did with one saga.
CONTINUED, COMPENSATED, FAILED, SKIPPED = "continued", "compensated", "failed", "skipped"
_ABANDONED = (SagaStatus.EXECUTING.value, SagaStatus.COMPENSATING.value)


@dataclass(frozen=True)
class Recovered:
    """One saga the worker took: its id, its name, and what came of it."""

    saga_id: str
    saga_name: str
    outcome: str
    detail: str = ""


class RecoveryWorker:
    """Finds sagas whose process died, and resumes them (#971)."""

    def __init__(
        self,
        sagas: Iterable[type[Saga]],
        *,
        config: SagaConfig | None = None,
        interval: float = 30.0,
        batch_size: int = 100,
        worker_id: str | None = None,
    ) -> None:
        self._classes = {self._name(cls): cls for cls in sagas}
        self._config = config
        self.interval, self.batch_size = interval, batch_size
        self.worker_id = worker_id or f"recovery-worker-{uuid.uuid4()}"
        self._stopped = asyncio.Event()

    @staticmethod
    def _name(cls: type[Saga]) -> str:
        return getattr(cls, "saga_name", None) or cls.__name__

    @property
    def config(self) -> SagaConfig:
        return self._config or get_config()

    def stop(self) -> None:
        """End :meth:`run` after the current pass."""
        self._stopped.set()

    async def run(self) -> None:
        """A pass every ``interval`` seconds, until :meth:`stop`."""
        while not self._stopped.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("Recovery pass failed; trying again next time")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopped.wait(), timeout=self.interval)

    async def run_once(self) -> list[Recovered]:
        """One pass: every abandoned saga found is resumed; returns what was done."""
        done: list[Recovered] = []
        storage = self.config.storage
        for runs, names in self._sources():
            if storage is not None:  # the lease tells a dead process from a slow one
                for record in await self._candidates(runs, names):
                    recovered = await self._take(storage, runs, record)
                    done += [recovered] if recovered else []
            done += await self._expired_waits(runs, names)
        return done

    def _sources(self) -> list[tuple[Runs, set[str]]]:
        """Where the given classes record their runs, each store once with its classes."""
        found: dict[int, tuple[Runs, set[str]]] = {}
        for name, cls in self._classes.items():
            runs = runs_of(cls(config=self.config), self.config.storage)
            if runs is not None:
                found.setdefault(runs.key, (runs, set()))[1].add(name)
        return list(found.values())

    async def _expired_waits(self, runs: Runs, names: set[str]) -> list[Recovered]:
        """Compensate the sagas stopped before a pivot past their ``max_wait`` (#974)."""
        with system_scope():
            stopped = await runs.listed(SagaStatus.FORWARD_RECOVERY, self.batch_size)
        done: list[Recovered] = []
        for summary in stopped:
            name, saga_id = summary.get("saga_name"), str(summary["saga_id"])
            if name not in names:
                continue
            with tenant_scope(summary.get("tenant_id") or "default"):
                record = await runs.record(saga_id)
                saga = self._classes[name](config=self.config)
                limit = _wait_limit(saga, record)
                if limit is not None and _waited(record) >= limit:
                    given_up = await self._give_up(saga, saga_id, name, limit)
                    done += [given_up] if given_up else []
        return done

    async def _give_up(self, saga: Saga, saga_id: str, name: str, limit: float) -> Recovered | None:
        from sagaz.core.storage.saga_log import NotAwaitingRecoveryError

        note = f"waited over max_wait ({limit:g} s) for a person"
        try:
            status = await saga.compensate_stopped(saga_id, ordered_by=self.worker_id, note=note)
        except NotAwaitingRecoveryError:
            return None  # a person, or another worker, decided first
        logger.warning(f"Saga {name} ({saga_id}) compensated: it {note}")
        outcome = COMPENSATED if status == SagaStatus.ROLLED_BACK else FAILED
        return Recovered(saga_id, name, outcome, note)

    async def _candidates(self, runs: Runs, names: set[str]) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        with system_scope():  # every tenant's sagas
            for status in (SagaStatus.EXECUTING, SagaStatus.COMPENSATING):
                records = await runs.listed(status, self.batch_size)
                found += [r for r in records if r.get("saga_name") in names]
        return found

    async def _take(
        self, storage: SagaStorage, runs: Runs, record: dict[str, Any]
    ) -> Recovered | None:
        saga_id, name = str(record["saga_id"]), str(record["saga_name"])
        lease = RunLease(storage, saga_id, self._lease_seconds(), holder=self.worker_id)
        if not await lease.take():
            return None  # its process is alive, or another worker has it
        try:
            with tenant_scope(record.get("tenant_id") or "default"):
                if await runs.status_of(saga_id) not in _ABANDONED:
                    return None  # another worker finished it since it was listed
                return await self._resume(saga_id, name)
        finally:
            await lease.give_back()

    def _lease_seconds(self) -> float:
        seconds = self.config.run_lease
        return seconds if isinstance(seconds, int | float) and seconds > 0 else DEFAULT_RUN_LEASE

    async def _resume(self, saga_id: str, name: str) -> Recovered:
        from sagaz.core.exceptions import SagaFailedError
        from sagaz.core.storage.saga_log import NotAwaitingRecoveryError

        saga = self._classes[name](config=self.config)
        logger.info(f"Recovering saga {name} ({saga_id}): its process is gone")
        try:
            await saga.continue_resumed(saga_id)
            return Recovered(saga_id, name, CONTINUED)
        except (NotAwaitingRecoveryError, ValueError):
            pass  # not a forward resume under way: compensate it
        except SagaFailedError as error:
            return Recovered(saga_id, name, CONTINUED, f"ended {error.status.value}")
        try:
            status = await saga.resume_compensation(saga_id)
        except ValueError as error:  # no step chart, or nothing to resume
            logger.warning(f"Cannot recover saga {name} ({saga_id}): {error}")
            return Recovered(saga_id, name, SKIPPED, str(error))
        outcome = COMPENSATED if status == SagaStatus.ROLLED_BACK else FAILED
        return Recovered(saga_id, name, outcome, status.value)


def _wait_limit(saga: Saga, record: dict[str, Any]) -> float | None:
    """The ``max_wait`` of the handler that stopped *record* before a pivot, if any."""
    stop = (record.get("metadata") or {}).get("forward_recovery")
    if not isinstance(stop, dict) or stop.get("reversible") is not True:
        return None
    handler = saga._forward_recovery_handlers.get(str(stop.get("failed_step")))
    meta = getattr(handler, "_saga_forward_recovery_meta", None)
    limit = getattr(meta, "max_wait", None)
    return float(limit) if isinstance(limit, int | float) else None


def _waited(record: dict[str, Any]) -> float:
    """Seconds since *record* was last stored: since the saga stopped."""
    stored = record.get("updated_at")
    if isinstance(stored, str):
        stored = datetime.fromisoformat(stored)
    if not isinstance(stored, datetime):
        return 0.0
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stored).total_seconds()
