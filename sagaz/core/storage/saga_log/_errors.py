"""The saga log's conflicts (ADR-041)."""

from __future__ import annotations

from sagaz.core.storage.core.errors import ConcurrencyError as StorageConcurrencyError
from sagaz.core.storage.core.errors import StorageError


class ConcurrencyError(StorageConcurrencyError, RuntimeError):
    """A transaction changed since it was read (``expected_version`` mismatch).

    It is also ``sagaz.core.storage.ConcurrencyError``, so either one catches it (#692);
    it stays a ``RuntimeError``, as before.
    """

    def __init__(self, message: str = "Concurrent modification detected") -> None:
        # The message alone: the storage error's details would change str() and the
        # messages shown to operators.
        StorageError.__init__(self, message)


class NotAwaitingRecoveryError(ConcurrencyError):
    """A resume or a resolution of a transaction that is not in ``forward_recovery`` (#715).

    Another operator resumed or resolved it first, or it never stopped for forward
    recovery. Nothing was written.
    """
