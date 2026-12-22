"""A worker that finds sagas whose process died and finishes them (#971).

When a process dies while a saga runs or compensates, the saga stays ``executing`` or
``compensating``, its effects in place. A :class:`RecoveryWorker`, run like the outbox
worker, finds such sagas and resumes them without a person:

1. It lists the sagas stored ``executing`` or ``compensating`` whose saga class it was
   given (``RecoveryWorker([OrderSaga, ...])``).
2. It takes each one's run lease (``saga-run:<id>``). The process running a saga holds
   that lease and renews it, so a slow saga is never taken; the lease only frees once
   its process stopped renewing it for ``SagaConfig.run_lease`` seconds. Two workers
   never take the same saga.
3. It resumes the saga in its tenant: a forward resume that a stop interrupted goes on
   (``continue_resumed``); any other run is compensated (``resume_compensation``, which
   needs ``use_step_statechart=True``). A step that was running when the process died
   is left in doubt and reported, unless its compensation covers a start
   (``@compensate(when="started")``, #968), which undoes it.

Sagas in ``forward_recovery`` are not listed: they wait for a person. A storage without
the lease operations is left alone, since a worker could not tell a dead process.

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
from typing import TYPE_CHECKING, Any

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
        storage = self.config.storage
        if storage is None:
            return []
        done: list[Recovered] = []
        for record in await self._candidates(storage):
            recovered = await self._take(storage, record)
            if recovered is not None:
                done.append(recovered)
        return done

    async def _candidates(self, storage: SagaStorage) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        with system_scope():  # every tenant's sagas
            for status in (SagaStatus.EXECUTING, SagaStatus.COMPENSATING):
                records = await storage.list_sagas(status=status, limit=self.batch_size)
                found += [r for r in records or [] if r.get("saga_name") in self._classes]
        return found

    async def _take(self, storage: SagaStorage, record: dict[str, Any]) -> Recovered | None:
        saga_id, name = str(record["saga_id"]), str(record["saga_name"])
        lease = RunLease(storage, saga_id, self._lease_seconds(), holder=self.worker_id)
        if not await lease.take():
            return None  # its process is alive, or another worker has it
        try:
            with tenant_scope(record.get("tenant_id") or "default"):
                if not await self._still_abandoned(storage, saga_id):
                    return None  # another worker finished it since it was listed
                return await self._resume(saga_id, name)
        finally:
            await lease.give_back()

    @staticmethod
    async def _still_abandoned(storage: SagaStorage, saga_id: str) -> bool:
        """Whether *saga_id* is still executing or compensating, read under the lease."""
        state = await storage.load_saga_state(saga_id)
        status = (state or {}).get("status")
        status = str(getattr(status, "value", status) or "")
        return status in (SagaStatus.EXECUTING.value, SagaStatus.COMPENSATING.value)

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
