"""A running saga's lease, which tells a slow saga from one whose process died (#971).

While a saga runs (``run()``, or a forward resume) with a storage, its process holds the
storage slot ``saga-run:<saga_id>`` and renews it every third of
``SagaConfig.run_lease``. A :class:`~sagaz.core.recovery_worker.RecoveryWorker` resumes
a saga left ``executing`` or ``compensating`` only once it takes that slot itself, that
is once the lease expired: a slow saga keeps renewing it, a dead process does not.

A storage that does not offer the slot operations has no lease, and the worker cannot
tell, so it leaves such sagas alone.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from asyncio import sleep as _sleep  # not asyncio.sleep: tests patch that
from typing import TYPE_CHECKING

from sagaz.core.logger import get_logger

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots

logger = get_logger(__name__)

DEFAULT_RUN_LEASE = 60.0


def run_key(saga_id: str) -> str:
    """The storage slot a running saga's process holds."""
    return f"saga-run:{saga_id}"


class RunLease:
    """Hold and renew the lease of *saga_id* on *storage* while the body runs."""

    def __init__(
        self,
        storage: TriggerSlots | None,
        saga_id: str,
        lease: float = DEFAULT_RUN_LEASE,
        holder: str | None = None,
    ) -> None:
        self.storage, self.key, self.lease = storage, run_key(saga_id), lease
        self.holder = holder or str(uuid.uuid4())
        self.held = False
        self._renewing: asyncio.Task[None] | None = None

    async def take(self) -> bool:
        """Take the lease; False when another holder has it (or the storage cannot)."""
        if self.storage is None:
            return False
        try:
            self.held = await self.storage.acquire_slot(self.key, 1, self.holder, self.lease)
        except NotImplementedError:
            return False
        except Exception as error:  # the run goes on; the worker will leave it alone
            logger.warning(f"Could not take the run lease {self.key}: {error}")
            return False
        if self.held:
            self._renewing = asyncio.create_task(self._renew())
        return self.held

    async def give_back(self) -> None:
        if self._renewing is not None:
            self._renewing.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await self._renewing
        if self.held and self.storage is not None:
            with contextlib.suppress(Exception):
                await self.storage.release_slot(self.key, self.holder)
        self.held = False

    async def _renew(self) -> None:
        assert self.storage is not None
        while True:
            await _sleep(self.lease / 3)
            try:
                await self.storage.renew_slot(self.key, self.holder, self.lease)
            except Exception as error:
                logger.warning(f"Could not renew the run lease {self.key}: {error}")

    async def __aenter__(self) -> RunLease:
        await self.take()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await uninterrupted_give_back(self)


async def uninterrupted_give_back(lease: RunLease) -> None:
    """Give the lease back even while the task is being cancelled."""
    task = asyncio.ensure_future(lease.give_back())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
