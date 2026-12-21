"""Deprecated (#775): import from :mod:`sagaz.core.storage.transfer`.

Importing ``sagaz.storage.transfer.service`` imports this package first, so this warning
covers both modules.
"""

import warnings

from sagaz.core.storage.transfer.service import (
    TransferConfig,
    TransferErrorPolicy,
    TransferProgress,
    TransferResult,
    TransferService,
    transfer_data,
)

warnings.warn(
    "sagaz.storage.transfer (and sagaz.storage.transfer.service) is deprecated and will be "
    "removed in 3.0: import from sagaz.core.storage.transfer.service",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = [
    "TransferConfig",
    "TransferErrorPolicy",
    "TransferProgress",
    "TransferResult",
    "TransferService",
    "transfer_data",
]
