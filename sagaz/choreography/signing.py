"""Signed choreography events: a participant cannot be impersonated (#672).

Whoever can publish on a shared bus can otherwise publish a ``choreography.compensate``
that undoes a transaction, a ``choreography.pivoted`` that prevents one, or business
events in another participant's name. With signing, each participant has an Ed25519 key,
the engine signs what the participant publishes, and every engine verifies what it
receives before it claims the delivery.

**The envelope (#724).** A signed event carries ``signature``: ``{"v": "1", "alg":
"ed25519", "key": <key id>, "sig": <base64>}``. It signs :func:`canonical_bytes`: a
domain prefix and the canonical JSON of every field but ``signature``,
``trace_context`` (rewritten by tracing on the way) and ``recorded_at`` (set by a store).
The lineage, ``source`` and the deadline are signed, so changing them on the way
invalidates the event. An event without ``signature`` has the envelope it had before.

**Keys (#725).** A :class:`ParticipantKey` signs for one participant. A :class:`KeyRing`
holds the public keys a verifier trusts, by participant and key id: several keys of one
participant are valid at once (a rotation), and a revoked key id is refused. A ring is
configured by hand, or read from the manifests on the map (:meth:`KeyRing.from_manifests`),
where each engine publishes its participants' public keys.

**Signing (#726).** ``ChoreographyEngine(signing=Signing(...))`` signs every event its
participants publish, the control events it publishes for them included (a deadline's
compensation, compensation reports, pivots), with the key of the event's ``source``,
right before it reaches the bus or the outbox relay. Every transport carries the field.

**Verifying (#727).** Before a delivery is claimed, ``verify="report"`` logs and counts an
event that fails and handles it; ``verify="enforce"`` refuses it (not handled, not
claimed). ``scope="control"`` verifies the events that decide a transaction's fate
(:data:`CONTROL_EVENTS`); ``scope="all"`` every event. Failures are counted in
``sagaz_choreography_events_unverified_total{participant,event_type,reason}``.

The ``cryptography`` package is needed to sign and verify: ``pip install
'sagaz[signing]'``. Confidentiality is out of scope: events are signed, not encrypted.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import ModuleType
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sagaz.choreography.events import COMPENSATE, COMPENSATED, PARTICIPANT, PIVOTED, Event
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.canonical import canonical_value

if TYPE_CHECKING:
    import prometheus_client
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    from sagaz.choreography.registry import Manifest

__all__ = [
    "ALGORITHM",
    "CONTROL_EVENTS",
    "REASONS",
    "KeyRing",
    "ParticipantKey",
    "PublicKey",
    "Signing",
    "canonical_bytes",
]

logger = logging.getLogger("sagaz.choreography")

VERSION = "1"
ALGORITHM = "ed25519"
#: The control events that decide a transaction's fate: what ``scope="control"`` verifies.
CONTROL_EVENTS = frozenset({COMPENSATE, PIVOTED, COMPENSATED, PARTICIPANT})
#: Why an event fails verification.
REASONS = ("unsigned", "malformed", "unknown_key", "revoked_key", "wrong_signer", "bad_signature")
_PREFIX = b"sagaz-choreography-event-signature-v1\n"
_UNSIGNED = frozenset({"signature", "trace_context", "recorded_at"})
_INSTALL = "signing events needs the cryptography package: pip install 'sagaz[signing]'"


def canonical_bytes(event: Event) -> bytes:
    """The bytes a signature covers: a prefix and the canonical JSON of the envelope.

    Every field of ``Event.to_dict()`` but ``signature``, ``trace_context`` and
    ``recorded_at``, with sorted keys and no whitespace, in UTF-8.
    """
    envelope = {k: v for k, v in event.to_dict().items() if k not in _UNSIGNED}
    encoded = json.dumps(
        canonical_value(envelope), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return _PREFIX + encoded.encode("utf-8")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _ed25519() -> ModuleType:
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover - the extra is installed in CI
        raise ImportError(_INSTALL) from exc
    return ed25519


@dataclass(frozen=True)
class PublicKey:
    """A key a verifier trusts for *participant*: Ed25519, 32 raw bytes in base64."""

    participant: str
    key_id: str
    public: str
    revoked: bool = False

    def loaded(self) -> Ed25519PublicKey:
        key: Ed25519PublicKey = _ed25519().Ed25519PublicKey.from_public_bytes(
            base64.b64decode(self.public)
        )
        return key

    def to_dict(self) -> dict[str, Any]:
        return {"participant": self.participant, "key_id": self.key_id, "public": self.public}


@dataclass(frozen=True)
class ParticipantKey:
    """The private key one participant signs with, and its id."""

    participant: str
    key_id: str
    private: Ed25519PrivateKey = field(repr=False)

    @classmethod
    def generate(cls, participant: str, key_id: str | None = None) -> ParticipantKey:
        """A new key for *participant*; *key_id* defaults to ``<participant>-<random>``."""
        private = _ed25519().Ed25519PrivateKey.generate()
        return cls(participant, key_id or f"{participant}-{uuid4().hex[:12]}", private)

    @classmethod
    def from_private_bytes(cls, participant: str, key_id: str, raw: bytes) -> ParticipantKey:
        """A key from its 32 raw private bytes (from a secret store)."""
        return cls(participant, key_id, _ed25519().Ed25519PrivateKey.from_private_bytes(raw))

    @property
    def public(self) -> PublicKey:
        from cryptography.hazmat.primitives import serialization

        raw = self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return PublicKey(self.participant, self.key_id, _b64(raw))

    def sign(self, event: Event) -> Event:
        """*event* with its signature."""
        value = self.private.sign(canonical_bytes(event))
        signature = {"v": VERSION, "alg": ALGORITHM, "key": self.key_id, "sig": _b64(value)}
        return replace(event, signature=signature)


class KeyRing:
    """The public keys a verifier trusts, by participant and key id (#725)."""

    def __init__(self, keys: Iterable[PublicKey] = ()) -> None:
        self._keys: dict[str, PublicKey] = {}
        for key in keys:
            self.add(key)

    def add(self, key: PublicKey) -> None:
        """Trust *key*; a key id names one participant's key only."""
        known = self._keys.get(key.key_id)
        if known is not None and known.participant != key.participant:
            msg = f"key {key.key_id!r} is {known.participant!r}'s, not {key.participant!r}'s"
            raise SagaDefinitionError(msg)
        self._keys[key.key_id] = key if known is None or not known.revoked else known

    def revoke(self, key_id: str) -> None:
        """Refuse *key_id* from now on, whoever presents it."""
        known = self._keys.get(key_id)
        self._keys[key_id] = (
            replace(known, revoked=True) if known else PublicKey("", key_id, "", True)
        )

    def keys_of(self, participant: str) -> list[PublicKey]:
        """The valid keys of *participant*: more than one during a rotation."""
        return [k for k in self._keys.values() if k.participant == participant and not k.revoked]

    @classmethod
    def from_manifests(cls, manifests: Iterable[Manifest]) -> KeyRing:
        """The keys the live manifests publish: trust follows who can write the registry."""
        return cls(
            PublicKey(m.participant, kid, pub) for m in manifests for kid, pub in m.keys.items()
        )

    def check(self, event: Event) -> str | None:
        """Why *event* fails verification (one of :data:`REASONS`), or ``None`` if it passes."""
        signature = event.signature
        if not signature:
            return "unsigned"
        if signature.get("v") != VERSION or signature.get("alg") != ALGORITHM:
            return "malformed"
        key = self._keys.get(signature.get("key", ""))
        if key is None:
            return "unknown_key"
        if key.revoked:
            return "revoked_key"
        if key.participant != event.source:
            return "wrong_signer"
        try:
            key.loaded().verify(base64.b64decode(signature.get("sig", "")), canonical_bytes(event))
        except Exception:  # InvalidSignature, or a value that is not base64
            return "bad_signature"
        return None


@dataclass
class Signing:
    """How an engine signs what its participants publish and verifies what they receive.

    *keys* are the private keys of the participants this engine runs, one per participant
    (the current one of a rotation). *ring* is what it trusts; by default the public halves
    of *keys* only. *verify* is ``"off"``, ``"report"`` or ``"enforce"``; *scope*
    ``"control"`` or ``"all"``.
    """

    keys: Iterable[ParticipantKey] = ()
    ring: KeyRing | None = None
    verify: str = "report"
    scope: str = "control"
    _by_participant: dict[str, ParticipantKey] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.verify not in ("off", "report", "enforce"):
            msg = f"verify must be 'off', 'report' or 'enforce', not {self.verify!r}"
            raise SagaDefinitionError(msg)
        if self.scope not in ("control", "all"):
            msg = f"scope must be 'control' or 'all', not {self.scope!r}"
            raise SagaDefinitionError(msg)
        self._by_participant = {}
        for key in self.keys:
            if key.participant in self._by_participant:
                msg = f"two signing keys for {key.participant!r}: give the current one only"
                raise SagaDefinitionError(msg)
            self._by_participant[key.participant] = key
        if self.ring is None:
            self.ring = KeyRing(k.public for k in self._by_participant.values())

    def public_keys(self, participant: str) -> Mapping[str, str]:
        """The public key this engine signs *participant*'s events with, by id."""
        key = self._by_participant.get(participant)
        return {} if key is None else {key.key_id: key.public.public}

    def sign(self, event: Event) -> Event:
        """*event* signed with its source's key; unchanged when there is none."""
        key = self._by_participant.get(event.source or "")
        return event if key is None else key.sign(event)

    def admit(self, participant: str, event: Event) -> bool:
        """Whether *participant* may handle *event*: it verifies, or is not enforced."""
        if self.verify == "off" or (
            self.scope == "control" and event.event_type not in CONTROL_EVENTS
        ):
            return True
        assert self.ring is not None  # set in __post_init__
        reason = self.ring.check(event)
        if reason is None:
            return True
        _count(participant, event.event_type, reason)
        refused = self.verify == "enforce"
        logger.warning(
            "%s %s %r from %r (%s): %s",
            participant,
            "refuses" if refused else "would refuse",
            event.event_type,
            event.source,
            event.event_id,
            reason,
        )
        return not refused


UNVERIFIED: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    UNVERIFIED = Counter(
        "sagaz_choreography_events_unverified_total",
        "Choreography events that failed signature verification, by reason (#727)",
        ["participant", "event_type", "reason"],
    )
except ImportError:  # pragma: no cover - prometheus-client is optional
    UNVERIFIED = None


def _count(participant: str, event_type: str, reason: str) -> None:
    if UNVERIFIED is not None:
        UNVERIFIED.labels(participant=participant, event_type=event_type, reason=reason).inc()
