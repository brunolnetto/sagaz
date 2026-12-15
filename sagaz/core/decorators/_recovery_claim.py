"""One operator wins on the classic saga storage (#717, #835).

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
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.decorators._stored_run import STOPPED
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.storage.saga_log._model import NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage

#: Saga name of the records that hold the claims on forward recovery decisions.
CLAIM_RECORD_NAME = f"{RESERVED_SAGA_PREFIX}recovery_claims__"
_AWAITING = SagaStatus.FORWARD_RECOVERY.value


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


def claim_id(saga_id: str, stop: str) -> str:
    """The id of the claim record on *saga_id*'s *stop* (a digest: ids may hold anything)."""
    digest = hashlib.sha256(f"{saga_id}\0{stop}".encode()).hexdigest()[:40]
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


class RecoveryClaim:
    """A won claim on the decision of one stop of one saga, on the classic storage."""

    def __init__(self, storage: SagaStorage, saga_id: str, stop: str) -> None:
        self.storage = storage
        self.saga_id = saga_id
        self.stop = stop

    @classmethod
    async def acquire(
        cls, storage: SagaStorage, saga_id: str, *, decision: str, by: str
    ) -> RecoveryClaim:
        """Claim the decision on *saga_id*'s current stop, or raise ``NotAwaitingRecoveryError``.

        *decision* (``resume`` or ``resolve``) and *by* are kept in the claim, for whoever
        looks at why a request lost.
        """
        state = await awaiting(storage, saga_id)
        claim = cls(storage, saga_id, stop_of(state))
        fields = {
            "saga_id": saga_id,
            "stop": claim.stop,
            "decision": decision,
            "by": by,
            "claimed_at": datetime.now(UTC).isoformat(),
        }
        created = await storage.create_saga_state(
            claim.record_id, CLAIM_RECORD_NAME, SagaStatus.COMPLETED, [], fields
        )
        if not created:
            msg = f"saga {saga_id}: another operator already decided this stop"
            raise NotAwaitingRecoveryError(msg)
        if not await claim.still_open():  # the read before the insert was stale
            await claim.release()
            raise _refuse(saga_id, await storage.load_saga_state(saga_id))
        return claim

    @property
    def record_id(self) -> str:
        return claim_id(self.saga_id, self.stop)

    async def still_open(self) -> bool:
        """Whether the saga still waits on the stop claimed: nothing was decided on it."""
        state = await self.storage.load_saga_state(self.saga_id)
        return state is not None and status_of(state) == _AWAITING and stop_of(state) == self.stop

    async def release(self) -> None:
        await self.storage.delete_saga_state(self.record_id)

    async def release_if_undecided(self) -> None:
        """Give the claim back if the decision changed nothing: a refused or failed request."""
        if await self.still_open():
            await self.release()
