"""Per-tenant encryption of saga data at rest (ADR-020, phase 2).

Wrap the saga log to encrypt each tenant's saga context, step results, event
payloads and snapshots with that tenant's own AES-256-GCM key (since 3.0 the log is
the only record of a saga's state)::

    from sagaz.core.tenant.encryption import EncryptedSagaLogStore, EnvKeyProvider

    log = EncryptedSagaLogStore(PostgreSQLSagaLogStore(url), EnvKeyProvider())
    configure(SagaConfig(saga_log=log))

``EncryptedSagaStorage`` does the same for what a saga storage still keeps.

Keys come from a :class:`KeyProvider`: environment variables
(:class:`EnvKeyProvider`), AWS KMS (:class:`AwsKmsKeyProvider`) or Vault Transit
(:class:`VaultTransitKeyProvider`), or your own implementation.
Requires the ``cryptography`` package (``pip install 'sagaz[encryption]'``).
"""

from sagaz.core.tenant._errors import TenantDecryptionError, TenantKeyError
from sagaz.core.tenant.encryption._cipher import (
    ENVELOPE_FIELD,
    TenantCipher,
    associated_data,
    is_encrypted,
)
from sagaz.core.tenant.encryption._keys import (
    CachingKeyProvider,
    DataKey,
    EnvKeyProvider,
    KeyProvider,
)
from sagaz.core.tenant.encryption._kms import AwsKmsKeyProvider
from sagaz.core.tenant.encryption._saga_log import EncryptedSagaLogStore
from sagaz.core.tenant.encryption._storage import EncryptedSagaStorage
from sagaz.core.tenant.encryption._vault import VaultTransitKeyProvider

__all__ = [
    "ENVELOPE_FIELD",
    "AwsKmsKeyProvider",
    "CachingKeyProvider",
    "DataKey",
    "EncryptedSagaLogStore",
    "EncryptedSagaStorage",
    "EnvKeyProvider",
    "KeyProvider",
    "TenantCipher",
    "TenantDecryptionError",
    "TenantKeyError",
    "VaultTransitKeyProvider",
    "associated_data",
    "is_encrypted",
]
