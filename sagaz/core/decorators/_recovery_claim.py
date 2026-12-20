"""One operator wins on the classic saga storage (#717, #835, #915).

docs/reference/saga-lifecycle.md, "One operator wins": two people may resume or resolve
the same stopped saga at once, and exactly one succeeds. The unified saga log enforces it
itself (a version-checked status change). The classic saga storage has no compare-and-set
on a status, so the decision is claimed there first, with an atomic insert of a reserved
record (``create_saga_state``), as the #569 step keys are.

The claim is keyed by the saga id and the stop it answers (``stop_id``, written in the
record's ``metadata.forward_recovery`` when the run stops), so the next stop of the same
saga can be decided again. After the insert the record is read once more: a claim taken
on a stale read (the stop was already decided, or the saga stopped again) is given back
and refused. A claim whose decision then recorded nothing is given back as well, so a
corrected request can win it.

A claim holds for a lease (#915): ``claimed_at`` plus ``SagaConfig.recovery_claim_lease``
seconds, which only has to cover the time from the claim to the recorded decision. A
holder that died in between leaves a claim that a later request takes over once the lease
expired, if the saga still waits on the same stop. The claims of a stop are numbered
(generations): a takeover of generation *n* is the atomic insert of generation *n + 1*,
so one takeover wins without a compare-and-delete. Before recording, the holder checks
that its lease still holds and that no newer generation exists (fencing). While the stop
is open no claim record is deleted, only marked released, so the generations stay
contiguous; once the decision is recorded the winner deletes the older ones.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.decorators._stored_run import STOPPED
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.storage.saga_log._model import NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage

#: Saga name of the records that hold the claims on forward recovery decisions.
CLAIM_RECORD_NAME = f"{RESERVED_SAGA_PREFIX}recovery_claims__"
#: Seconds a claim holds before a request may take it over (``recovery_claim_lease``).
DEFAULT_LEASE = 60.0
_AWAITING = SagaStatus.FORWARD_RECOVERY.value
#: Attempts at one generation whose record is deleted between the insert and the read.
_RETRIES = 8

Clock = Callable[[], datetime]


def now() -> datetime:
    """The claims' clock (UTC); tests move it."""
    return datetime.now(UTC)


def status_of(state: dict[str, Any]) -> str:
    status = state.get("status")
    return str(getattr(status, "value", status))


def stop_of(state: dict[str, Any]) -> str:
    """The stop a classic record waits on: its ``stop_id``, else its stopped step."""
    stopped = (state.get("metadata") or {}).get(STOPPED) or {}
    stop_id = stopped.get("stop_id")
    if stop_id:
        return str(stop_id)
    # A record stopped before stop ids were written: one claim for its stop.
    return f"unnumbered:{stopped.get('failed_step') or ''}"


def claim_id(saga_id: str, stop: str, generation: int = 0) -> str:
    """The id of generation *generation* of the claim on *saga_id*'s *stop*.

    A digest, as ids may hold anything. Generation 0 keeps the id claims had before
    they were numbered (#913), so such a claim reads as generation 0.
    """
    key = f"{saga_id}\0{stop}" if generation == 0 else f"{saga_id}\0{stop}\0{generation}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:40]
    return f"{CLAIM_RECORD_NAME}:{digest}"


def _refuse(saga_id: str, state: dict[str, Any] | None) -> NotAwaitingRecoveryError:
    found = None if state is None else status_of(state)
    msg = f"saga {saga_id} is {found}, not forward_recovery: nothing to resume or resolve"
    return NotAwaitingRecoveryError(msg)


async def awaiting(storage: SagaStorage, saga_id: str) -> dict[str, Any]:
    """*saga_id*'s classic record; ``NotAwaitingRecoveryError`` unless in forward_recovery."""
    state = await storage.load_saga_state(saga_id)
    if state is None:
        msg = f"no stored state for saga {saga_id}"
        raise ValueError(msg)
    if status_of(state) != _AWAITING:
        raise _refuse(saga_id, state)
    return dict(state)


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class HeldClaim:
    """A claim record as found: who holds it, for what, and until when."""

    generation: int
    by: str
    decision: str
    expires_at: datetime | None
    released: bool

    @classmethod
    def of(cls, record: dict[str, Any], generation: int, lease: float) -> HeldClaim:
        """Read a claim record; one written before leases (#913) holds for *lease*."""
        fields = record.get("context") or {}
        expires = _parse_time(fields.get("expires_at"))
        claimed = _parse_time(fields.get("claimed_at"))
        if expires is None and claimed is not None:
            expires = claimed + timedelta(seconds=lease)
        return cls(
            generation=generation,
            by=str(fields.get("by") or ""),
            decision=str(fields.get("decision") or ""),
            expires_at=expires,
            released=bool(fields.get("released_at")),
        )

    def live(self, at: datetime) -> bool:
        """Whether the claim still holds at *at*: not released and its lease not expired."""
        return not self.released and (self.expires_at is None or at < self.expires_at)

    def refusal(self, saga_id: str) -> NotAwaitingRecoveryError:
        until = self.expires_at.isoformat() if self.expires_at else "it is released"
        msg = (
            f"saga {saga_id}: another operator ({self.by or 'unnamed'}, {self.decision or 'a'} "
            f"decision) holds the claim on this stop until {until}"
        )
        return NotAwaitingRecoveryError(msg)


class RecoveryClaim:
    """A won claim on the decision of one stop of one saga, on the classic storage."""

    def __init__(
        self,
        storage: SagaStorage,
        saga_id: str,
        stop: str,
        generation: int = 0,
        *,
        lease: float = DEFAULT_LEASE,
        clock: Clock | None = None,
    ) -> None:
        self.storage = storage
        self.saga_id = saga_id
        self.stop = stop
        self.generation = generation
        self.lease = lease
        self.clock: Clock = clock or now
        self.expires_at: datetime | None = None

    @classmethod
    async def acquire(
        cls,
        storage: SagaStorage,
        saga_id: str,
        *,
        decision: str,
        by: str,
        lease: float | None = None,
        clock: Clock | None = None,
    ) -> RecoveryClaim:
        """Claim the decision on *saga_id*'s current stop, or raise ``NotAwaitingRecoveryError``.

        Generation 0 is tried first; a claim found there that still holds refuses the
        request, one whose lease expired is taken over by inserting the next generation.
        *decision* (``resume`` or ``resolve``) and *by* are kept in the claim, for whoever
        looks at why a request lost.
        """
        state = await awaiting(storage, saga_id)
        lease = DEFAULT_LEASE if lease is None else lease
        claim = cls(storage, saga_id, stop_of(state), lease=lease, clock=clock)
        await claim._win(decision, by)
        if not await claim.still_open():  # the read before the insert was stale
            await claim.release()
            raise _refuse(saga_id, await storage.load_saga_state(saga_id))
        try:
            await claim.fence()  # a newer generation, left by a request given back meanwhile
        except NotAwaitingRecoveryError:
            await claim.release()
            raise
        return claim

    async def _win(self, decision: str, by: str) -> None:
        """Insert the first generation free after the stale ones, or refuse."""
        retries = 0
        while not await self._insert(decision, by):
            found = await self.storage.load_saga_state(self.record_id)
            if found is None:  # deleted since: the stop was decided, or a request gave up
                retries += 1
                if retries > _RETRIES or not await self.still_open():
                    raise _refuse(self.saga_id, await self.storage.load_saga_state(self.saga_id))
                continue
            held = HeldClaim.of(found, self.generation, self.lease)
            if held.live(self.clock()):
                raise held.refusal(self.saga_id)
            self.generation += 1  # a takeover: its holder died before deciding

    async def _insert(self, decision: str, by: str) -> bool:
        claimed_at = self.clock()
        self.expires_at = claimed_at + timedelta(seconds=self.lease)
        fields = {
            "saga_id": self.saga_id,
            "stop": self.stop,
            "generation": self.generation,
            "decision": decision,
            "by": by,
            "claimed_at": claimed_at.isoformat(),
            "lease_seconds": self.lease,
            "expires_at": self.expires_at.isoformat(),
        }
        return await self.storage.create_saga_state(
            self.record_id, CLAIM_RECORD_NAME, SagaStatus.COMPLETED, [], fields
        )

    @property
    def record_id(self) -> str:
        return claim_id(self.saga_id, self.stop, self.generation)

    async def still_open(self) -> bool:
        """Whether the saga still waits on the stop claimed: nothing was decided on it."""
        state = await self.storage.load_saga_state(self.saga_id)
        return state is not None and status_of(state) == _AWAITING and stop_of(state) == self.stop

    async def fence(self) -> None:
        """Refuse unless this claim may still record: its lease holds, none newer exists.

        Called right before the decision is recorded. A holder that stalled past its
        lease stops here, whether or not another request took the stop over yet.
        """
        if self.expires_at is not None and self.clock() >= self.expires_at:
            msg = (
                f"saga {self.saga_id}: the claim on this stop expired at "
                f"{self.expires_at.isoformat()} before the decision was recorded; try again"
            )
            raise NotAwaitingRecoveryError(msg)
        newer = await self.storage.load_saga_state(
            claim_id(self.saga_id, self.stop, self.generation + 1)
        )
        if newer is not None:
            held = HeldClaim.of(newer, self.generation + 1, self.lease)
            msg = f"saga {self.saga_id}: another operator ({held.by}) took this stop over"
            raise NotAwaitingRecoveryError(msg)

    async def release(self) -> None:
        """Give the claim back: deleted once the stop is closed, else marked released.

        A claim of an open stop is kept, so the generations stay contiguous: a deleted
        one would let a request win it again under a newer one.
        """
        if not await self.still_open():
            await self.storage.delete_saga_state(self.record_id)
            return
        found = await self.storage.load_saga_state(self.record_id)
        fields = dict((found or {}).get("context") or {})
        fields["released_at"] = self.clock().isoformat()
        await self.storage.save_saga_state(
            self.record_id, CLAIM_RECORD_NAME, SagaStatus.COMPLETED, [], fields
        )

    async def finish(self) -> None:
        """After the request: give the claim back if nothing was decided, else clean up.

        Once the decision is recorded the stop is closed and no request can win a claim
        on it, so the generations before this one are deleted; this one is kept.
        """
        if await self.still_open():
            await self.release()
            return
        for generation in range(self.generation):
            await self.storage.delete_saga_state(claim_id(self.saga_id, self.stop, generation))
