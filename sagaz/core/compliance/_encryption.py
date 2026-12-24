"""Field-level encryption of sensitive context values (#947).

:func:`encrypt_context` replaces the value of each sensitive key (:func:`is_sensitive`)
with ``{"_encrypted": True, "_value": <envelope>}``: the value's JSON encrypted with
AES-256-GCM (the envelope of :mod:`sagaz.core._aead`), with the key name as authenticated
data. It needs ``cryptography`` (``pip install 'sagaz[encryption]'``).

The key is ``<key-id>:<base64 32-byte key>`` entries separated by commas (a bare base64
key is id ``1``): the first encrypts, every one decrypts, by the key id in the
envelope. A passphrase is refused since 3.0. Values that 2.x encrypted with a key
derived from a passphrase decrypt with the entry :func:`passphrase_key` gives for it.

Releases before 2.7.0 XOR-obfuscated the value (a hex string in ``_value``), which is
not encryption. :func:`decrypt_context` still reads such values, with a
``DeprecationWarning``, so that stored data stays readable; nothing writes them since
3.0, which removed ``simple_encrypt`` and ``simple_decrypt``.
"""

from __future__ import annotations

import base64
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
_XOR_READ = (
    "a context value XOR-obfuscated by a release before 2.7.0 was read: it is not "
    "encrypted, so save the context again to store it encrypted with AES-256-GCM"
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
    except ValueError as exc:
        msg = (
            f"{exc}. A passphrase is refused since 3.0: give '<key-id>:<base64 32-byte key>' "
            "entries, and add passphrase_key(<passphrase>) to them to read what 2.x "
            "encrypted with that passphrase"
        )
        raise ValueError(msg) from exc


def passphrase_key(passphrase: str) -> str:
    """The key entry under which 2.x encrypted with *passphrase*: ``passphrase:<base64>``.

    Add it after your own key, so that the values it encrypted still decrypt while new
    values are encrypted with your key: ``f"k1:{new_key},{passphrase_key(old)}"``.
    """
    derived = hashlib.scrypt(
        passphrase.encode(), salt=b"sagaz-compliance-key-v1", n=2**14, r=8, p=1, dklen=32
    )
    return f"{_PASSPHRASE_KEY_ID}:{base64.b64encode(derived).decode()}"


def _aad(field: str) -> bytes:
    return json.dumps(["sagaz-compliance", _aead.VERSION, field]).encode()


def _xor(data: bytes, encryption_key: str) -> bytes:
    key_bytes = encryption_key.encode()
    return bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(data))


def _xor_decrypt(encrypted_hex: str, encryption_key: str) -> str:
    try:
        return _xor(bytes.fromhex(encrypted_hex), encryption_key).decode()
    except Exception as e:
        logger.error(f"Decryption failed: {e}")
        return encrypted_hex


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
        warnings.warn(_XOR_READ, DeprecationWarning, stacklevel=4)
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
