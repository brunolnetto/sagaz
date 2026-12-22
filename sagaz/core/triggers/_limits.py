"""``@trigger(rate_limit=, max_concurrent=)``, enforced through the saga storage (#972, #976).

- **rate_limit** (sagas per second): each event reserves a start ``1/rate_limit`` seconds
  after the previous one, and waits for it. All replicas on the storage share the
  reservations. An event whose start would be more than ``rate_limit_max_wait`` seconds
  away is refused and logged: the queue is bounded, and a wait in memory is lost if the
  process stops.
- **max_concurrent**: each saga the trigger starts holds a slot until it ends, however it
  ends; a slot whose process died is freed when its lease expires. An event over the
  limit is skipped and logged, not queued. The count is of this trigger's sagas only.

When the storage fails, the limit holds: the event does not start a saga, and the
failure is logged. A storage without these operations (``NotImplementedError``) is
limited per process, with a warning.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import TYPE_CHECKING

from sagaz.core.logger import get_logger
from sagaz.core.storage.interfaces._trigger_slots import LocalTriggerSlots, TriggerSlots

if TYPE_CHECKING:
    from sagaz.core.triggers.decorators import TriggerMetadata

logger = get_logger(__name__)

#: How long a slot holds without a renewal (seconds); renewed every third of it.
SLOT_LEASE = 60.0

_local = LocalTriggerSlots()
_warned: set[str] = set()


def per_process_store() -> TriggerSlots:
    """The limits of this process alone (no storage configured)."""
    return _local


def _per_process(key: str) -> TriggerSlots:
    if key not in _warned:
        _warned.add(key)
        logger.warning(
            f"Trigger {key}: the saga storage cannot share trigger limits, so each process "
            "applies rate_limit and max_concurrent on its own"
        )
    return _local


class Refused(Exception):  # noqa: N818 - a verdict, not an error to raise to users
    """The event does not start a saga: over a limit, or the storage failed."""


async def _call(store: TriggerSlots, key: str, operation: str, *args: object) -> object:
    """*operation* on the storage, else per process; a storage failure refuses the event."""
    try:
        return await getattr(store, operation)(key, *args)
    except NotImplementedError:
        return await getattr(_per_process(key), operation)(key, *args)
    except Exception as error:
        logger.error(f"Trigger {key}: the storage failed ({error}); the event is held")
        raise Refused from error


async def wait_for_rate(store: TriggerSlots, key: str, metadata: TriggerMetadata) -> None:
    """Reserve this event's start and wait for it; :class:`Refused` past the bound."""
    if not metadata.rate_limit:
        return
    wait = await _call(
        store, key, "reserve_rate", 1 / metadata.rate_limit, metadata.rate_limit_max_wait
    )
    if wait is None:
        logger.warning(
            f"Trigger {key}: rate_limit ({metadata.rate_limit}/s) would hold the event more "
            f"than {metadata.rate_limit_max_wait}s; it is refused"
        )
        raise Refused
    if isinstance(wait, int | float) and wait > 0:
        await asyncio.sleep(wait)


class Held:
    """A slot this process holds for one saga, renewed until :meth:`release`."""

    def __init__(self, store: TriggerSlots, key: str, holder: str) -> None:
        self.store, self.key, self.holder = store, key, holder
        self._renewing = asyncio.create_task(_renew(store, key, holder))

    async def release(self) -> None:
        self._renewing.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._renewing
        with contextlib.suppress(Refused):
            await _call(self.store, self.key, "release_slot", self.holder)


async def take_slot(store: TriggerSlots, key: str, metadata: TriggerMetadata) -> Held | None:
    """One of the trigger's ``max_concurrent`` slots, or None without a limit."""
    if not metadata.max_concurrent:
        return None
    holder = str(uuid.uuid4())
    taken = await _call(store, key, "acquire_slot", metadata.max_concurrent, holder, SLOT_LEASE)
    if not taken:
        logger.warning(
            f"Trigger {key}: max_concurrent ({metadata.max_concurrent}) reached; "
            "the event is skipped"
        )
        raise Refused
    return Held(store, key, holder)


async def _renew(store: TriggerSlots, key: str, holder: str) -> None:
    while True:
        await asyncio.sleep(SLOT_LEASE / 3)
        with contextlib.suppress(Refused):
            await _call(store, key, "renew_slot", holder, SLOT_LEASE)
