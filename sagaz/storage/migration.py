"""Deprecated (#775): import from :mod:`sagaz.core.storage.migration`.

It re-exports that module, and :func:`transfer_data` and :class:`TransferResult` of
:mod:`sagaz.core.storage.transfer.service`, until its removal in 3.0.
"""

import warnings

from sagaz.core.storage.migration import (
    MigrationResult,
    SagaStorageMigrator,
    VerificationResult,
)
from sagaz.core.storage.transfer.service import TransferResult, transfer_data

warnings.warn(
    "sagaz.storage.migration is deprecated and will be removed in 3.0: import from "
    "sagaz.core.storage.migration (and sagaz.core.storage.transfer.service for "
    "transfer_data and TransferResult)",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = [
    "MigrationResult",
    "SagaStorageMigrator",
    "TransferResult",
    "VerificationResult",
    "transfer_data",
]
