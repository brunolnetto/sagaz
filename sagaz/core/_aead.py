"""AES-256-GCM envelopes shared by tenant, snapshot and compliance encryption.

An envelope is the JSON object ``{"v": 1, "alg": "A256GCM", "key": <key id>, "nonce":
<base64>, "ct": <base64>}``: a random 96-bit nonce, and the ciphertext with its
authentication tag. The key id names the key that encrypted it, so data written under
an older key still decrypts once a newer key encrypts (key rotation). The authenticated
data is not stored: each caller binds a ciphertext to where it belongs (a tenant, a
snapshot, a field), so a ciphertext moved elsewhere fails to decrypt.

``cryptography`` (``pip install 'sagaz[encryption]'``) is imported only when a key is
used, so this module imports without it.
"""

from __future__ import annotations

import base64
import binascii
import os
from typing import Any

#: Key of the single-entry dict that replaces an encrypted value in storage.
ENVELOPE_FIELD = "__sagaz_encrypted__"
ALGORITHM = "A256GCM"
VERSION = 1
NONCE_BYTES = 12
KEY_BYTES = 32  # AES-256


class EnvelopeError(ValueError):
    """An envelope that does not open: malformed, or failing authentication."""


def require_cryptography(feature: str) -> None:
    """Raise ``MissingDependencyError`` naming the ``encryption`` extra if it is missing."""
    try:
        import cryptography  # noqa: F401
    except ImportError as exc:
        from sagaz.core.exceptions import MissingDependencyError

        package = "cryptography"
        raise MissingDependencyError(package, feature) from exc


def is_encrypted(value: object) -> bool:
    """Whether *value* is ``{"__sagaz_encrypted__": <envelope>}``."""
    return isinstance(value, dict) and len(value) == 1 and ENVELOPE_FIELD in value


def supported(envelope: object) -> bool:
    """Whether *envelope* is of the version and algorithm this module writes."""
    return (
        isinstance(envelope, dict)
        and envelope.get("v") == VERSION
        and envelope.get("alg") == ALGORITHM
    )


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def seal(key: bytes, key_id: str, plaintext: bytes, aad: bytes) -> dict[str, Any]:
    """Encrypt *plaintext* under *key* (named *key_id*), authenticating *aad* with it."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {
        "v": VERSION,
        "alg": ALGORITHM,
        "key": key_id,
        "nonce": _b64(nonce),
        "ct": _b64(ciphertext),
    }


def open_envelope(envelope: dict[str, Any], key: bytes, aad: bytes) -> bytes:
    """The plaintext of *envelope*; :class:`EnvelopeError` if it does not authenticate."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        nonce = base64.b64decode(envelope["nonce"])
        return AESGCM(key).decrypt(nonce, base64.b64decode(envelope["ct"]), aad)
    except (InvalidTag, ValueError, KeyError, TypeError) as exc:
        msg = "authentication failed (wrong key, or the data was altered)"
        raise EnvelopeError(msg) from exc


def decode_key(value: bytes | str, source: str) -> bytes:
    """A 32-byte key, given raw or base64-encoded; ``ValueError`` naming *source* if not."""
    if isinstance(value, str):
        try:
            value = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            msg = f"{source} is not valid base64"
            raise ValueError(msg) from exc
    if len(value) != KEY_BYTES:
        msg = f"{source} must be a {KEY_BYTES}-byte key (base64-encoded in text)"
        raise ValueError(msg)
    return value


def parse_keys(spec: str, source: str) -> dict[str, bytes]:
    """Keys from ``<key-id>:<base64 key>`` entries separated by commas.

    The first entry encrypts and every entry decrypts (key rotation). A bare base64
    value is key id ``1``. ``ValueError`` naming *source* if an entry is not a key.
    """
    keys: dict[str, bytes] = {}
    for raw in filter(None, (part.strip() for part in spec.split(","))):
        key_id, sep, encoded = raw.rpartition(":")
        key_id = key_id if sep else "1"
        keys[key_id] = decode_key(encoded, f"{source} (key {key_id!r})")
    if not keys:
        msg = f"{source} is empty"
        raise ValueError(msg)
    return keys
