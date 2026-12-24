"""A participant state on a SQLite saga log, where 2.x tests used ``SQLiteParticipantState``.

3.0 removed the classic SQLite participant state; the durable state is the saga log
(:class:`SagaLogParticipantState`). ``close()`` closes the log, so a test can reopen the
same file as a restarted process would.
"""

from __future__ import annotations

from sagaz.choreography.state.saga_log import SagaLogParticipantState
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore


def sqlite_log_state(path: str) -> SagaLogParticipantState:
    """The participant state on the SQLite saga log at *path*."""
    return SagaLogParticipantState(SQLiteSagaLogStore(path))
