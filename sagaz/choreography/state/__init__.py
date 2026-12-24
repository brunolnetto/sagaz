"""Durable memory of choreography participants (#448).

A participant keeps its state in memory (:class:`InMemoryParticipantState`, the default,
lost on a restart) or on the saga log (:class:`SagaLogParticipantState`, built by the
engine from ``saga_log=``). 3.0 removed the SQLite and PostgreSQL participant states and
their ``choreography_*`` tables: pass the database to ``saga_log=`` instead.
"""

from __future__ import annotations

from sagaz.choreography.state._base import ParticipantState
from sagaz.choreography.state.memory import InMemoryParticipantState
from sagaz.choreography.state.saga_log import SagaLogParticipantState

#: Where 3.0 sends a participant state URL it no longer takes.
MIGRATION_GUIDE = "docs/releases/migrating-to-3.0.md"


def create_participant_state(url: str) -> ParticipantState:
    """A participant state for *url*: ``memory://`` only.

    A ``sqlite://`` or ``postgresql://`` URL named a classic participant state, removed in
    3.0; it raises ``ValueError`` pointing at ``saga_log=``.
    """
    if url.startswith("memory://"):
        return InMemoryParticipantState()
    if url.startswith(("sqlite://", "postgresql://", "postgres://")):
        msg = (
            f"participant state {url!r}: the SQLite and PostgreSQL participant states were "
            "removed in 3.0. Pass the database to saga_log= instead, and move existing "
            f"state with `sagaz migrate unify` (see {MIGRATION_GUIDE})"
        )
        raise ValueError(msg)
    msg = f"Unsupported participant state URL {url!r}: use memory://, or saga_log= for a database"
    raise ValueError(msg)


__all__ = [
    "InMemoryParticipantState",
    "ParticipantState",
    "SagaLogParticipantState",
    "create_participant_state",
]
