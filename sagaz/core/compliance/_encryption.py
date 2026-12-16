"""Field-level encryption of sensitive context values (#947).

:func:`encrypt_context` replaces the value of each sensitive key (:func:`is_sensitive`)
with ``{"_encrypted": True, "_value": <envelope>}``: the value's JSON encrypted with
AES-256-GCM (the envelope of :mod:`sagaz.core._aead`), with the key name as authenticated
data. It needs ``cryptography`` (``pip install 'sagaz[encryption]'``).

The key is ``<key-id>:<base64 32-byte key>`` entries separated by commas (a bare base64
key is id ``1``): the first encrypts, every one decrypts, by the key id in the
envelope. Any other string is taken as a passphrase, deprecated: an AES key is derived
from it with scrypt, with a ``DeprecationWarning``.

Earlier releases XOR-obfuscated the value (a hex string in ``_value``), which is not
encryption. :func:`decrypt_context` still reads such values, with a
``DeprecationWarning``; :func:`simple_encrypt` and :func:`simple_decrypt`, the XOR
itself, are deprecated and will be removed in 3.0.
"""

from __future__ import annotations

import hashlib
import json
import logging
import warnings
from functools import lru_cache
from typing import Any

import sagaz.core._aead as _aead

logger = logging.getLogger(__name__)

_FEATURE = "ComplianceConfig encryption (#947)"
_PASSPHRASE_KEY_ID = "passphrase"
_XOR_DEPRECATED = (
    "XOR obfuscation (simple_encrypt/simple_decrypt, and the hex values they wrote) is "
    "not encryption and will be removed in 3.0: encrypt_context now uses AES-256-GCM"
)


class ComplianceDecryptionError(ValueError):
    """A context value that does not decrypt: wrong or missing key, or altered data."""


def is_sensitive(key: str) -> bool:
    """Determine if a context key contains sensitive data"""
    sensitive_keywords = [
        "password",
        "token",
        "secret",
        "key",
        "ssn",
        "credit",
        "card",
        "cvv",
        "pin",
    ]
    key_lower = key.lower()
    return any(keyword in key_lower for keyword in sensitive_keywords)


@lru_cache(maxsize=16)
def compliance_keys(encryption_key: str) -> dict[str, bytes]:
    """The AES keys of *encryption_key*, the encrypting one first (see the module)."""
    _aead.require_cryptography(_FEATURE)
    try:
        return _aead.parse_keys(encryption_key, "ComplianceConfig.encryption_key")
    except ValueError:
        pass
    warnings.warn(
        "ComplianceConfig.encryption_key is not a base64 32-byte key, so an AES key is "
        "derived from it as a passphrase; pass '<key-id>:<base64 key>' entries instead "
        "(passphrases are deprecated and will be refused in 3.0)",
        DeprecationWarning,
        stacklevel=4,
    )
    derived = hashlib.scrypt(
        encryption_key.encode(), salt=b"sagaz-compliance-key-v1", n=2**14, r=8, p=1, dklen=32
    )
    return {_PASSPHRASE_KEY_ID: derived}


def _aad(field: str) -> bytes:
    return json.dumps(["sagaz-compliance", _aead.VERSION, field]).encode()


def _xor(data: bytes, encryption_key: str) -> bytes:
    key_bytes = encryption_key.encode()
    return bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(data))


def simple_encrypt(text: str, encryption_key: str | None) -> str:
    """XOR obfuscation, not encryption. Deprecated: use :func:`encrypt_context`."""
    warnings.warn(_XOR_DEPRECATED, DeprecationWarning, stacklevel=2)
    if not encryption_key:
        return text
    return _xor(text.encode(), encryption_key).hex()


def _xor_decrypt(encrypted_hex: str, encryption_key: str) -> str:
    try:
        return _xor(bytes.fromhex(encrypted_hex), encryption_key).decode()
    except Exception as e:
        logger.error(f"Decryption failed: {e}")
        return encrypted_hex


def simple_decrypt(encrypted_hex: str, encryption_key: str | None) -> str:
    """Undo :func:`simple_encrypt`. Deprecated: use :func:`decrypt_context`."""
    warnings.warn(_XOR_DEPRECATED, DeprecationWarning, stacklevel=2)
    if not encryption_key:
        return encrypted_hex
    return _xor_decrypt(encrypted_hex, encryption_key)


def encrypt_context(context: dict[str, Any], encryption_key: str | None) -> dict[str, Any]:
    """*context* with each sensitive value encrypted (AES-256-GCM); unchanged without a key."""
    if not encryption_key:
        return context
    keys = compliance_keys(encryption_key)
    key_id, key = next(iter(keys.items()))
    encrypted: dict[str, Any] = {}
    for name, value in context.items():
        if is_sensitive(name):
            plaintext = json.dumps(value, default=str).encode()
            encrypted[name] = {
                "_encrypted": True,
                "_value": _aead.seal(key, key_id, plaintext, _aad(name)),
            }
        else:
            encrypted[name] = value
    return encrypted


def _decrypt_value(name: str, sealed: object, encryption_key: str) -> object:
    if isinstance(sealed, str):  # XOR-obfuscated by an earlier release
        warnings.warn(_XOR_DEPRECATED, DeprecationWarning, stacklevel=4)
        return _xor_decrypt(sealed, encryption_key)
    if not isinstance(sealed, dict) or not _aead.supported(sealed):
        msg = f"context value {name!r} is encrypted in an unsupported format"
        raise ComplianceDecryptionError(msg)
    key_id = sealed.get("key")
    key = compliance_keys(encryption_key).get(str(key_id))
    if key is None:
        msg = f"context value {name!r} was encrypted with key {key_id!r}, which is not configured"
        raise ComplianceDecryptionError(msg)
    try:
        return json.loads(_aead.open_envelope(sealed, key, _aad(name)))
    except _aead.EnvelopeError as exc:
        msg = f"context value {name!r}: {exc}"
        raise ComplianceDecryptionError(msg) from exc


def decrypt_context(context: dict[str, Any], encryption_key: str | None) -> dict[str, Any]:
    """*context* with each value :func:`encrypt_context` encrypted decrypted again."""
    if not encryption_key:
        return context
    decrypted: dict[str, Any] = {}
    for name, value in context.items():
        if isinstance(value, dict) and value.get("_encrypted"):
            decrypted[name] = _decrypt_value(name, value.get("_value"), encryption_key)
        else:
            decrypted[name] = value
    return decrypted
