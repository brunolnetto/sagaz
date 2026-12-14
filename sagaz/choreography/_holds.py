"""Late completions: a participant keeps its actions until the transaction settles (#817).

A completion event normally makes a participant forget the actions it would compensate
(and, since #816, remember the transaction as completed). A completion that is late by
the transaction's event-time deadline does not: the deadline's owner answers it with a
compensation, which must find those actions. The participant holds them until one of:

- the compensation arrives: it undoes them, as for any compensation;
- an on-time completion of the same transaction arrives: it forgets them, as before;
- ``hold`` seconds pass (on its clock, from when it recorded the late completion) and
  neither came. The owner judged the completion on time then: an event's arrival is
  judged on the clock of the participant that records it, so the owner can accept a
  completion that reached another participant after the allowed lateness. The
  participant forgets the actions, as it would have on time.

``hold=None`` waits for the compensation (or an on-time completion) however long it
takes. Holds are kept in this process: one whose time had not come when the engine
stopped is not settled after a restart (its actions stay in a durable participant state
until a compensation arrives).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import sagaz.choreography._lateness as _lateness
import sagaz.core._checks as _checks
from sagaz.choreography._identity import Named, ended
from sagaz.core._poller import Poller
from sagaz.core.tenant import tenant_scope

logger = logging.getLogger("sagaz.choreography")

#: How long a participant holds a late completion's actions by default (seconds).
DEFAULT_HOLD = 300.0


class Settled(Named, Protocol):
    """What settling reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    async def forget(self, correlation_id: str) -> None: ...


@dataclass(frozen=True)
class Hold:
    """*saga* holds its actions in *correlation_id* (of *tenant_id*) until *until*."""

    saga: Settled
    tenant_id: str
    correlation_id: str
    until: datetime


class Holds:
    """The late completions an engine's participants hold, settled every *poll_interval*."""

    def __init__(self, hold: float | None = DEFAULT_HOLD, poll_interval: float = 1.0) -> None:
        _checks.number("late_completion_hold", hold, inclusive=True, optional=True)
        self.hold = None if hold is None else timedelta(seconds=hold)
        self._held: dict[tuple[str, str, str], Hold] = {}
        self._poller = Poller(self._check, poll_interval, name="choreography-holds")

    def __len__(self) -> int:
        return len(self._held)

    @property
    def running(self) -> bool:
        return self._poller.running

    def keep(self, saga: Settled, tenant_id: str, correlation_id: str, at: datetime) -> None:
        """*saga* recorded a late completion of *correlation_id* at *at*: hold its actions."""
        if self.hold is None:
            return  # until the compensation, however long it takes
        key = (saga.name, tenant_id, correlation_id)
        if key not in self._held:  # the first late completion starts the wait
            self._held[key] = Hold(saga, tenant_id, correlation_id, at + self.hold)
        self._poller.start()

    async def settle(self, now: datetime | None = None) -> int:
        """Forget the actions of the holds whose time came, unless their transaction ended.

        Returns how many were forgotten.
        """
        now = now or _lateness.utcnow()
        forgotten = 0
        for key, hold in list(self._held.items()):
            if hold.until > now:
                continue
            del self._held[key]
            with tenant_scope(hold.tenant_id):
                if await ended(hold.saga, hold.correlation_id) is not None:
                    continue  # compensated (or completed on time) meanwhile
                logger.warning(
                    "%s forgets its actions in %s: no compensation came for its late"
                    " completion by %s",
                    hold.saga.name,
                    hold.correlation_id,
                    hold.until.isoformat(),
                )
                await hold.saga.forget(hold.correlation_id)
            forgotten += 1
        return forgotten

    async def stop(self) -> None:
        await self._poller.stop()

    async def _check(self) -> None:
        try:
            await self.settle()
        except Exception:
            logger.exception("Settling held late completions failed")
