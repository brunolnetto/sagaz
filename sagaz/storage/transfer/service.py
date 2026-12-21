"""Deprecated (#775): import from :mod:`sagaz.core.storage.transfer.service`.

The warning comes from :mod:`sagaz.storage.transfer`, imported first.
"""

from sagaz.core.storage.transfer.service import (
    TransferConfig,
    TransferErrorPolicy,
    TransferProgress,
    TransferResult,
    TransferService,
    transfer_data,
)

__all__ = [
    "TransferConfig",
    "TransferErrorPolicy",
    "TransferProgress",
    "TransferResult",
    "TransferService",
    "transfer_data",
]
