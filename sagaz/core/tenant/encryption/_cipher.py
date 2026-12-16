"""AES-256-GCM encryption of tenant values (ADR-020, phase 2)."""

from __future__ import annotations

import json
from typing import Any

from sagaz.core._aead import (
    ALGORITHM,
    ENVELOPE_FIELD,
    NONCE_BYTES,
    VERSION,
    EnvelopeError,
    is_encrypted,
    open_envelope,
    seal,
    supported,
)
from sagaz.core.tenant._errors import TenantDecryptionError
from sagaz.core.tenant.encryption._keys import KeyProvider

__all__ = [
    "ALGORITHM",
    "ENVELOPE_FIELD",
    "NONCE_BYTES",
    "VERSION",
    "TenantCipher",
    "associated_data",
    "is_encrypted",
]


def associated_data(tenant_id: str, saga_id: str, field: str) -> bytes:
    """Authenticated data binding a ciphertext to its tenant, saga and field."""
    return json.dumps(["sagaz", VERSION, tenant_id, saga_id, field]).encode()


class TenantCipher:
    """Encrypts JSON values with a tenant's key from a :class:`KeyProvider`.

    A value becomes ``{"__sagaz_encrypted__": {...}}`` holding the algorithm,
    the key reference (and wrapped data key, for KMS/Vault), a random 96-bit
    nonce and the ciphertext. The value's JSON is the plaintext; the tenant,
    saga id and field name are authenticated data, so a ciphertext moved to
    another tenant, saga or field fails to decrypt.
    """

    def __init__(self, provider: KeyProvider) -> None:
        self.provider = provider

    async def encrypt(self, tenant_id: str, value: Any, aad: bytes) -> dict[str, Any]:
        plaintext = json.dumps(value).encode()
        data_key = await self.provider.data_key(tenant_id)
        envelope = seal(data_key.key, data_key.key_ref, plaintext, aad)
        if data_key.wrapped is not None:
            envelope["edk"] = data_key.wrapped
        return {ENVELOPE_FIELD: envelope}

    async def decrypt(self, tenant_id: str, value: Any, aad: bytes) -> Any:
        """Decrypt an envelope; any other value is returned unchanged.

        Plain values are data written before encryption was enabled, which
        stays readable so encryption can be turned on without a migration.
        """
        if not is_encrypted(value):
            return value
        envelope = value[ENVELOPE_FIELD]
        if not supported(envelope):
            raise TenantDecryptionError(tenant_id, "unsupported envelope version or algorithm")
        key = await self.provider.resolve(tenant_id, envelope["key"], envelope.get("edk"))
        try:
            plaintext = open_envelope(envelope, key, aad)
        except EnvelopeError as exc:
            raise TenantDecryptionError(
                tenant_id, "authentication failed (wrong key, tenant, saga or field)"
            ) from exc
        return json.loads(plaintext)
