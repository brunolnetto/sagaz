"""Encryption of snapshots and replay logs at rest (#947).

Every snapshot storage encrypts the same way, in :class:`SnapshotStorage` itself, so no
backend has code of its own for it. With keys configured, a snapshot's ``context`` and a
replay log's ``context_override`` are stored as ``{"__sagaz_encrypted__": <envelope>}``:
the JSON of the value, compressed with zlib and then encrypted with AES-256-GCM (the
envelope of :mod:`sagaz.core._aead`, as the tenant encryption writes it). The ids, saga
and step names, status and timestamps stay in the clear, since the backends index and
query them. The snapshot id and saga id (the replay id, for a replay log) are
authenticated data: a ciphertext copied into another snapshot fails to decrypt.

Keys come from the storage's ``encryption=`` argument, or from the
``SAGAZ_SNAPSHOT_ENCRYPTION_KEYS`` environment variable when it is not given (the CLI and
workers). The first key encrypts; every key decrypts, by the key id in the envelope, so
keys rotate by adding a new one first. Without keys nothing is encrypted, and snapshots
written before encryption was turned on still read.
"""

from __future__ import annotations

import dataclasses
import json
import os
import zlib
from collections.abc import Callable, Coroutine, Mapping
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING, Any, Protocol, cast

import sagaz.core._aead as _aead
from sagaz.core.replay import (
    ReplayResult,
    SagaSnapshot,
    SnapshotDecryptionError,
    SnapshotKeyMissingError,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

ENV_VAR = "SAGAZ_SNAPSHOT_ENCRYPTION_KEYS"
_COMPRESSION = "zlib"
_FEATURE = "Snapshot encryption (#947)"


class SnapshotEncryption:
    """The keys that encrypt snapshots and replay logs at rest.

    *keys* maps a key id to a 32-byte AES-256 key (raw bytes, or base64 text). The
    first key encrypts; every key decrypts. Raises ``MissingDependencyError`` without
    ``cryptography`` (``pip install 'sagaz[encryption]'``) and ``ValueError`` for a key
    that is not 32 bytes::

        storage = RedisSnapshotStorage(
            "redis://localhost:6379",
            encryption=SnapshotEncryption({"2026-12": new_key, "2026-06": old_key}),
        )
    """

    def __init__(self, keys: Mapping[str, bytes | str]) -> None:
        _aead.require_cryptography(_FEATURE)
        if not keys:
            msg = "SnapshotEncryption needs at least one key"
            raise ValueError(msg)
        self._keys = {
            str(key_id): _aead.decode_key(key, f"snapshot encryption key {key_id!r}")
            for key_id, key in keys.items()
        }
        #: The id of the key that encrypts.
        self.key_id = next(iter(self._keys))

    @property
    def key_ids(self) -> list[str]:
        """The configured key ids, the encrypting one first."""
        return list(self._keys)

    @classmethod
    def from_spec(cls, spec: str, source: str = ENV_VAR) -> SnapshotEncryption:
        """Keys from ``<key-id>:<base64 key>`` entries separated by commas.

        A bare base64 value is key id ``1``. *source* names the setting in errors.
        """
        return cls(_aead.parse_keys(spec, source))

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SnapshotEncryption | None:
        """The keys of ``SAGAZ_SNAPSHOT_ENCRYPTION_KEYS``, or ``None`` when it is unset."""
        spec = (os.environ if environ is None else environ).get(ENV_VAR, "").strip()
        return cls.from_spec(spec, ENV_VAR) if spec else None

    # -- sealing --------------------------------------------------------------------

    def _seal(self, value: object, aad: bytes) -> dict[str, Any]:
        plaintext = zlib.compress(json.dumps(value, default=str).encode())
        envelope = _aead.seal(self._keys[self.key_id], self.key_id, plaintext, aad)
        envelope["zip"] = _COMPRESSION
        return {_aead.ENVELOPE_FIELD: envelope}

    def seal_snapshot(self, snapshot: SagaSnapshot) -> SagaSnapshot:
        """A copy of *snapshot* whose context is encrypted."""
        if _aead.is_encrypted(snapshot.context):
            return snapshot
        sealed = self._seal(snapshot.context, _snapshot_aad(snapshot))
        return dataclasses.replace(snapshot, context=sealed)

    def seal_replay(self, result: ReplayResult) -> ReplayResult:
        """A copy of *result* whose context override is encrypted."""
        if result.context_override is None or _aead.is_encrypted(result.context_override):
            return result
        sealed = self._seal(result.context_override, _replay_aad(str(result.replay_id)))
        return dataclasses.replace(result, context_override=sealed)

    # -- opening --------------------------------------------------------------------

    def _open(self, sealed: dict[str, Any], aad: bytes, what: str) -> object:
        envelope = sealed[_aead.ENVELOPE_FIELD]
        if not _aead.supported(envelope):
            msg = f"{what} is encrypted in an unsupported format"
            raise SnapshotDecryptionError(msg)
        key_id = envelope.get("key")
        key = self._keys.get(str(key_id))
        if key is None:
            msg = (
                f"{what} was encrypted with key {key_id!r}, which is not configured "
                f"(configured: {', '.join(self._keys)})"
            )
            raise SnapshotDecryptionError(msg)
        try:
            plaintext = _aead.open_envelope(envelope, key, aad)
            if envelope.get("zip") == _COMPRESSION:
                plaintext = zlib.decompress(plaintext)
            return json.loads(plaintext)
        except (_aead.EnvelopeError, zlib.error, ValueError) as exc:
            msg = f"{what} does not decrypt with key {key_id!r}: {exc}"
            raise SnapshotDecryptionError(msg) from exc


def _snapshot_aad(snapshot: SagaSnapshot) -> bytes:
    return json.dumps(
        ["sagaz-snapshot", _aead.VERSION, str(snapshot.saga_id), str(snapshot.snapshot_id)]
    ).encode()


def _replay_aad(replay_id: str) -> bytes:
    return json.dumps(["sagaz-replay", _aead.VERSION, replay_id]).encode()


def _no_key(what: str) -> SnapshotKeyMissingError:
    msg = (
        f"{what} is encrypted, but this storage has no encryption keys: pass "
        f"encryption=SnapshotEncryption(...) to the storage or set {ENV_VAR}"
    )
    return SnapshotKeyMissingError(msg)


def open_snapshot(snapshot: SagaSnapshot, encryption: SnapshotEncryption | None) -> SagaSnapshot:
    """*snapshot* with its context decrypted; a plaintext snapshot is returned as it is."""
    if not _aead.is_encrypted(getattr(snapshot, "context", None)):
        return snapshot
    what = f"snapshot {snapshot.snapshot_id} of saga {snapshot.saga_id}"
    if encryption is None:
        raise _no_key(what)
    context = cast(
        "dict[str, Any]", encryption._open(snapshot.context, _snapshot_aad(snapshot), what)
    )
    return dataclasses.replace(snapshot, context=context)


def open_replay_log(log: dict[str, Any], encryption: SnapshotEncryption | None) -> dict[str, Any]:
    """*log* with its context override decrypted; a plaintext log is returned as it is."""
    override = log.get("context_override")
    if not _aead.is_encrypted(override):
        return log
    what = f"replay log {log.get('replay_id')}"
    if encryption is None:
        raise _no_key(what)
    replay_id = str(log.get("replay_id"))
    opened = encryption._open(cast("dict[str, Any]", override), _replay_aad(replay_id), what)
    return {**log, "context_override": opened}


# -- applying it to every snapshot storage ----------------------------------------------


class _Encrypting(Protocol):
    """What the wrappers read of a snapshot storage."""

    @property
    def encryption(self) -> SnapshotEncryption | None: ...


#: The storage whose outermost call is running: the calls it makes to its own public
#: methods (``get_latest_snapshot`` reading through ``get_snapshot``, ``delete_snapshot``
#: reading the saga id) see the stored form, and only the outermost call decrypts.
_OUTER: ContextVar[object | None] = ContextVar("sagaz_snapshot_encryption", default=None)
_MARK = "__sagaz_snapshot_encryption__"


def _opened(result: object, encryption: SnapshotEncryption | None) -> object:
    if isinstance(result, SagaSnapshot):
        return open_snapshot(result, encryption)
    if isinstance(result, dict):
        return open_replay_log(result, encryption)
    if isinstance(result, list):
        return [_opened(item, encryption) for item in result]
    return result


def _sealed(value: object, encryption: SnapshotEncryption | None) -> object:
    if encryption is None:
        return value
    if isinstance(value, SagaSnapshot):
        return encryption.seal_snapshot(value)
    if isinstance(value, ReplayResult):
        return encryption.seal_replay(value)
    return value


Method = Callable[..., Coroutine[object, object, object]]


def _guarded(method: Method, argument: str | None, opens: bool) -> Method:
    """*method*, sealing its *argument* (if named) and opening its result (if *opens*).

    Only the outermost call of a storage does either; the calls it makes to its own
    public methods see the stored form, so deleting a snapshot needs no key.
    """

    @wraps(method)
    async def call(self: _Encrypting, *args: object, **kwargs: object) -> object:
        if _OUTER.get() is self:
            return await method(self, *args, **kwargs)
        if argument is not None:
            if args:
                args = (_sealed(args[0], self.encryption), *args[1:])
            elif argument in kwargs:
                kwargs[argument] = _sealed(kwargs[argument], self.encryption)
        token = _OUTER.set(self)
        try:
            result = await method(self, *args, **kwargs)
        finally:
            _OUTER.reset(token)
        return _opened(result, self.encryption) if opens else result

    setattr(call, _MARK, True)
    return call


#: The methods that write a snapshot or replay log, and the name of that argument.
WRITERS = {"save_snapshot": "snapshot", "save_replay_log": "replay_result"}
#: The methods that return snapshots or replay logs.
READERS = (
    "get_snapshot",
    "get_latest_snapshot",
    "get_snapshot_at_time",
    "list_snapshots",
    "get_replay_log",
    "list_replays",
)
#: The other methods: they read snapshots only for their ids.
OTHERS = ("delete_snapshot", "delete_expired_snapshots")


def _wrappable(cls: type, name: str) -> Method | None:
    member = cls.__dict__.get(name)
    if member is None:
        for base in cls.__mro__[1:]:
            if name in base.__dict__:
                member = base.__dict__[name]
                break
    if member is None or getattr(member, "__isabstractmethod__", False):
        return None
    if getattr(member, _MARK, False):
        return None
    return cast("Method", member)


def encrypt_at_rest(cls: type) -> None:
    """Wrap the snapshot and replay-log methods of storage class *cls* (#947)."""
    names: Iterable[str] = (*WRITERS, *READERS, *OTHERS)
    for name in names:
        method = _wrappable(cls, name)
        if method is not None:
            setattr(cls, name, _guarded(method, WRITERS.get(name), opens=name in READERS))
