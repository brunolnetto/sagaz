"""What the trigger limits share through the saga storage (#972, #976).

``@trigger(max_concurrent=N)`` holds a **slot** while each saga it started runs: taking
one is a single atomic operation, so events that arrive together cannot all pass, and
every replica on the same storage counts against the same limit. A slot is held under
a lease that the running process renews; if the process dies, the lease expires and
the slot is free again.

``@trigger(rate_limit=R)`` **reserves a start** ``1/R`` seconds after the previous one,
shared by all replicas: the event waits until its start, and is refused when that
would be more than ``max_wait`` seconds away (the queue is bounded).

A storage that does not offer these raises ``NotImplementedError``; the trigger engine
then limits each process on its own, and says so in a warning.
"""

from __future__ import annotations

import time


class TriggerSlots:
    """The operations; each backend implements them atomically."""

    async def acquire_slot(self, key: str, limit: int, holder: str, lease_seconds: float) -> bool:
        """Take one of *limit* slots of *key* for *holder*; False if all are held."""
        raise NotImplementedError

    async def renew_slot(self, key: str, holder: str, lease_seconds: float) -> None:
        """Extend *holder*'s slot of *key* by *lease_seconds* from now."""
        raise NotImplementedError

    async def release_slot(self, key: str, holder: str) -> None:
        """Give *holder*'s slot of *key* back (nothing if it holds none)."""
        raise NotImplementedError

    async def reserve_rate(self, key: str, interval: float, max_wait: float) -> float | None:
        """Reserve the next start of *key*, *interval* seconds after the previous one.

        Returns the seconds to wait before it, or ``None``, reserving nothing, when that
        would be more than *max_wait*.
        """
        raise NotImplementedError


class LocalTriggerSlots(TriggerSlots):
    """The operations within one process: the in-memory storage, and the fallback.

    Each method runs without awaiting in between, so it is atomic in the event loop.
    """

    def _held(self, key: str) -> dict[str, float]:
        slots: dict[str, dict[str, float]] = self.__dict__.setdefault("_trigger_slots", {})
        now = time.monotonic()
        held = {holder: until for holder, until in slots.get(key, {}).items() if until > now}
        slots[key] = held
        return held

    async def acquire_slot(self, key: str, limit: int, holder: str, lease_seconds: float) -> bool:
        held = self._held(key)
        if holder not in held and len(held) >= limit:
            return False
        held[holder] = time.monotonic() + lease_seconds
        return True

    async def renew_slot(self, key: str, holder: str, lease_seconds: float) -> None:
        held = self._held(key)
        if holder in held:
            held[holder] = time.monotonic() + lease_seconds

    async def release_slot(self, key: str, holder: str) -> None:
        self._held(key).pop(holder, None)

    async def reserve_rate(self, key: str, interval: float, max_wait: float) -> float | None:
        rates: dict[str, float] = self.__dict__.setdefault("_trigger_rates", {})
        now = time.monotonic()
        start = max(rates.get(key, now), now)
        if start - now > max_wait:
            return None
        rates[key] = start + interval
        return start - now
