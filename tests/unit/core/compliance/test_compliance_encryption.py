"""ComplianceManager encrypts sensitive context values with AES-256-GCM (#947)."""

from __future__ import annotations

import base64
import json
import os
from unittest.mock import patch

import pytest

from sagaz.core.compliance import (
    ComplianceConfig,
    ComplianceDecryptionError,
    ComplianceManager,
    decrypt_context,
    encrypt_context,
    passphrase_key,
)
from sagaz.core.compliance._encryption import compliance_keys
from sagaz.core.exceptions import MissingDependencyError

pytest.importorskip("cryptography")


def key_spec(*key_ids: str) -> tuple[str, dict[str, bytes]]:
    keys = {key_id: os.urandom(32) for key_id in key_ids}
    return ",".join(f"{kid}:{base64.b64encode(k).decode()}" for kid, k in keys.items()), keys


def manager(spec: str) -> ComplianceManager:
    return ComplianceManager(ComplianceConfig(enable_encryption=True, encryption_key=spec))


def test_a_sensitive_value_is_an_aes_gcm_envelope_not_the_plaintext():
    spec, _ = key_spec("k1")
    encrypted = manager(spec).encrypt_context({"card_number": "4532-1234", "amount": 10})
    sealed = encrypted["card_number"]
    assert sealed["_encrypted"] is True
    assert sealed["_value"]["alg"] == "A256GCM"
    assert sealed["_value"]["key"] == "k1"
    assert "4532-1234" not in json.dumps(encrypted)
    assert encrypted["amount"] == 10


def test_values_round_trip_with_their_json_types():
    spec, _ = key_spec("k1")
    mgr = manager(spec)
    context = {"api_secret": {"nested": [1, 2]}, "pin": 1234, "order_id": "o-1"}
    assert mgr.decrypt_context(mgr.encrypt_context(context)) == context


def test_rotation_decrypts_with_an_older_key():
    old_spec, old = key_spec("old")
    encrypted = encrypt_context({"token": "t"}, old_spec)
    rotated = "new:" + base64.b64encode(os.urandom(32)).decode() + "," + old_spec
    assert decrypt_context(encrypted, rotated) == {"token": "t"}
    assert encrypt_context({"token": "t"}, rotated)["token"]["_value"]["key"] == "new"


def test_an_unknown_key_id_is_refused():
    spec, _ = key_spec("old")
    encrypted = encrypt_context({"token": "t"}, spec)
    other, _ = key_spec("new")
    with pytest.raises(ComplianceDecryptionError, match="'old', which is not configured"):
        decrypt_context(encrypted, other)


def test_a_wrong_key_or_altered_value_fails_authentication():
    spec, _ = key_spec("k1")
    encrypted = encrypt_context({"token": "t"}, spec)
    wrong, _ = key_spec("k1")
    with pytest.raises(ComplianceDecryptionError, match="authentication failed"):
        decrypt_context(encrypted, wrong)

    moved = {"password": encrypted["token"]}  # the field name is authenticated
    with pytest.raises(ComplianceDecryptionError, match="authentication failed"):
        decrypt_context(moved, spec)


def test_an_unsupported_envelope_is_refused():
    spec, _ = key_spec("k1")
    with pytest.raises(ComplianceDecryptionError, match="unsupported"):
        decrypt_context({"token": {"_encrypted": True, "_value": {"v": 9}}}, spec)


def test_a_passphrase_is_refused_since_3_0():
    passphrase = f"passphrase-{os.urandom(4).hex()}"  # not cached by another test
    with pytest.raises(ValueError, match="passphrase is refused since 3.0"):
        manager(passphrase)


def test_values_a_passphrase_encrypted_in_2x_decrypt_with_its_key_entry():
    import hashlib

    from sagaz.core import _aead
    from sagaz.core.compliance._encryption import _aad

    passphrase = "old-passphrase"
    derived = hashlib.scrypt(  # how 2.x derived the key from a passphrase
        passphrase.encode(), salt=b"sagaz-compliance-key-v1", n=2**14, r=8, p=1, dklen=32
    )
    stored = {
        "ssn": {
            "_encrypted": True,
            "_value": _aead.seal(derived, "passphrase", b'"123-45-6789"', _aad("ssn")),
        }
    }
    new, _ = key_spec("k1")
    keys = f"{new},{passphrase_key(passphrase)}"
    assert decrypt_context(stored, keys) == {"ssn": "123-45-6789"}
    assert encrypt_context({"ssn": "x"}, keys)["ssn"]["_value"]["key"] == "k1"


def test_values_xor_obfuscated_before_2_7_still_read():
    raw = "old-xor-key"
    legacy = bytes(b ^ raw.encode()[i % len(raw)] for i, b in enumerate(b"tok")).hex()
    with pytest.warns(DeprecationWarning, match="XOR-obfuscated"):
        decrypted = decrypt_context({"token": {"_encrypted": True, "_value": legacy}}, raw)
    assert decrypted == {"token": "tok"}


def test_encryption_without_a_key_is_refused():
    with pytest.raises(ValueError, match="encryption_key is required"):
        ComplianceConfig(enable_encryption=True)


def test_a_missing_cryptography_names_the_extra():
    compliance_keys.cache_clear()
    spec, _ = key_spec("k1")
    with patch.dict("sys.modules", {"cryptography": None}):
        with pytest.raises(MissingDependencyError, match=r"sagaz\[encryption\]"):
            ComplianceConfig(enable_encryption=True, encryption_key=spec)
