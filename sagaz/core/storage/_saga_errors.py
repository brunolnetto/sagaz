"""The saga storage exceptions, in a module that imports nothing from sagaz.

``sagaz.core.storage.base`` re-exports them under their original import path. They live
here so that the storage error metrics can name them without importing ``base``, which
imports the storage interface, which imports the metrics.
"""


class SagaStorageError(Exception):
    """Base exception for saga storage operations"""


class SagaNotFoundError(SagaStorageError):
    """Raised when saga is not found in storage"""


class SagaStorageConnectionError(SagaStorageError):
    """Raised when storage connection fails"""
