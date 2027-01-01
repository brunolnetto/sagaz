"""Ids without a generator: derived from state (ADR-046 section 5, #1117).

An id minted during a run is ``uuid5`` over the transaction id, the participant and the
state's counter ``next_id``. ``uuid5`` is a SHA-1 hash, so the same inputs give the same
id in every process; the counter is part of the state, so a restart continues it. Only
the root id (the transaction id) comes from outside. Secrets, nonces and key ids are
never derived.
"""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID, uuid5

from sagaz.kernel._values import KernelState

#: The namespace of derived ids, fixed forever:
#: ``uuid5(NAMESPACE_URL, "https://github.com/brunolnetto/sagaz/kernel")``.
SAGAZ_NAMESPACE = UUID("44b3bc9a-b6d9-568c-9d69-d75d7d13ccf3")


def derive_id(transaction_id: str, participant: str, counter: int) -> str:
    """The id number *counter* of *participant* in *transaction_id*, as a UUID string."""
    if isinstance(counter, bool) or not isinstance(counter, int) or counter < 0:
        msg = f"the id counter is a non-negative int, got {counter!r}"
        raise ValueError(msg)
    return str(uuid5(SAGAZ_NAMESPACE, f"{transaction_id}/{participant}/{counter}"))


def mint_id(state: KernelState, participant: str) -> tuple[str, KernelState]:
    """The next id of *participant* in *state*'s transaction, and the state that counted it."""
    minted = derive_id(state.transaction_id, participant, state.next_id)
    return minted, replace(state, next_id=state.next_id + 1)
