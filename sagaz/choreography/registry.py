"""The registered view of a choreography's map: manifests, in a shared registry (#751, #752).

The participants of a choreography run in different services, so no process sees all of
them (#627). Each :class:`~sagaz.choreography.ChoreographyEngine` given ``registry=``
publishes a :class:`Manifest` per participant it runs: which choreography, which
participant, in which service and instance, what it handles, emits, compensates, pivots
on and joins, and which sagaz and definition versions it runs. Every instance refreshes
its manifests with a heartbeat; one that stops refreshing leaves the map once its
``ttl`` passed, so the registry shows what is deployed now.

Where manifests live:

- :class:`StorageManifestRegistry`: in a ``SagaStorage`` that every service shares,
  as reserved records (``__sagaz_choreography__:<name>``), as the tenant registry keeps
  tenants. Any process with the storage, the ``sagaz choreography map`` command
  included, reads them.
- :class:`InMemoryManifestRegistry`: in one process, for tests and single-process apps.

A manifest is identified by ``(choreography, participant, service, instance)``. During a
rolling deployment two instances of one participant may run different definition
versions; both are listed, each with its version and digest, and the map reports the
overlap (#753).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import sagaz.core._checks as _checks
from sagaz.choreography._observed import Observation, ObservedEdge, merge
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.tenant import DEFAULT_TENANT, tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Choreography
    from sagaz.core.storage.interfaces import SagaStorage

__all__ = [
    "MANIFEST_RECORD",
    "InMemoryManifestRegistry",
    "Manifest",
    "ManifestKey",
    "ManifestRegistry",
    "StorageManifestRegistry",
]

#: The prefix of the saga names manifests are stored under: ``<prefix>:<choreography>``.
MANIFEST_RECORD = f"{RESERVED_SAGA_PREFIX}choreography__"
#: The version of the layout :meth:`Manifest.to_dict` writes.
MANIFEST_SCHEMA = 1

#: ``(choreography, participant, service, instance)``: what identifies a manifest.
ManifestKey = tuple[str, str, str, str]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Manifest:
    """What one instance says about one participant it runs (#751).

    ``handles`` maps each handled event type to the types its handler declared it emits,
    or ``None`` when it declared none (``emits=`` left out, no role). ``emits`` are its
    entry points, known from its role. ``definition_version`` and ``definition_digest``
    are those of the engine's ``choreography=``, ``None`` without one.
    """

    choreography: str
    participant: str
    service: str
    instance: str
    handles: Mapping[str, frozenset[str] | None]
    emits: frozenset[str] = frozenset()
    compensates: frozenset[str] = frozenset()
    pivots: frozenset[str] = frozenset()
    joins: frozenset[frozenset[str]] = frozenset()
    formerly: tuple[str, ...] = ()
    sagaz_version: str = ""
    definition_version: str | None = None
    definition_digest: str | None = None
    started_at: datetime = field(default_factory=_now)
    heartbeat_at: datetime = field(default_factory=_now)
    ttl: float = 90.0
    #: The public keys the participant's events are signed with, by key id (#725).
    keys: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        error = SagaDefinitionError
        for name in ("choreography", "participant", "service", "instance"):
            value = _checks.text(f"Manifest {name}", getattr(self, name), error=error)
            if ":" in value:
                msg = f"Manifest {name} {value!r} may not contain ':'"
                raise error(msg)
        _checks.number("Manifest ttl", self.ttl, error=error)

    @property
    def key(self) -> ManifestKey:
        return (self.choreography, self.participant, self.service, self.instance)

    @property
    def expires_at(self) -> datetime:
        """When the manifest leaves the map unless it is refreshed."""
        return self.heartbeat_at + timedelta(seconds=self.ttl)

    def live(self, now: datetime | None = None) -> bool:
        """True until :attr:`expires_at`."""
        return (now or _now()) < self.expires_at

    def age(self, now: datetime | None = None) -> float:
        """Seconds since the last heartbeat: how fresh the manifest is."""
        return ((now or _now()) - self.heartbeat_at).total_seconds()

    def beat(self, now: datetime | None = None) -> Manifest:
        """The manifest refreshed at *now*."""
        return replace(self, heartbeat_at=now or _now())

    def to_dict(self) -> dict[str, Any]:
        """Plain data: sets as sorted lists, times in ISO 8601."""
        return {
            "schema": MANIFEST_SCHEMA,
            "choreography": self.choreography,
            "participant": self.participant,
            "service": self.service,
            "instance": self.instance,
            "handles": {
                kind: None if out is None else sorted(out)
                for kind, out in sorted(self.handles.items())
            },
            "emits": sorted(self.emits),
            "compensates": sorted(self.compensates),
            "pivots": sorted(self.pivots),
            "joins": sorted(sorted(types) for types in self.joins),
            "formerly": list(self.formerly),
            "sagaz_version": self.sagaz_version,
            "definition_version": self.definition_version,
            "definition_digest": self.definition_digest,
            "started_at": self.started_at.isoformat(),
            "heartbeat_at": self.heartbeat_at.isoformat(),
            "ttl": self.ttl,
            "keys": dict(sorted(self.keys.items())),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Manifest:
        """The manifest :meth:`to_dict` wrote; a newer layout is refused."""
        if data.get("schema") != MANIFEST_SCHEMA:
            msg = f"manifest schema {data.get('schema')!r} is not {MANIFEST_SCHEMA}"
            raise SagaDefinitionError(msg)
        handles = cast("Mapping[str, list[str] | None]", data["handles"])
        return cls(
            choreography=data["choreography"],
            participant=data["participant"],
            service=data["service"],
            instance=data["instance"],
            handles={k: None if v is None else frozenset(v) for k, v in handles.items()},
            emits=frozenset(data.get("emits", ())),
            compensates=frozenset(data.get("compensates", ())),
            pivots=frozenset(data.get("pivots", ())),
            joins=frozenset(frozenset(types) for types in data.get("joins", ())),
            formerly=tuple(data.get("formerly", ())),
            sagaz_version=data.get("sagaz_version", ""),
            definition_version=data.get("definition_version"),
            definition_digest=data.get("definition_digest"),
            started_at=datetime.fromisoformat(data["started_at"]),
            heartbeat_at=datetime.fromisoformat(data["heartbeat_at"]),
            ttl=float(data.get("ttl", 90.0)),
            keys=dict(data.get("keys") or {}),
        )


class ManifestRegistry(ABC):
    """Where the manifests of every service meet (#751).

    *heartbeat* is how often an engine refreshes its manifests (seconds); *ttl* how long
    a manifest stays on the map without a refresh. *ttl* must exceed *heartbeat*, so that
    one late refresh does not drop an instance. *clock* returns the current time.
    *on_cycle* is what an engine does when its manifests close a cycle across services
    (#753): ``"report"`` (an error log and ``engine.manifests.cycles``) or ``"refuse"``
    (``start()`` withdraws them and raises ``SagaDefinitionError``).
    """

    def __init__(
        self,
        *,
        heartbeat: float = 30.0,
        ttl: float = 90.0,
        clock: Callable[[], datetime] = _now,
        on_cycle: str = "report",
    ) -> None:
        _checks.number("heartbeat", heartbeat, error=SagaDefinitionError)
        if on_cycle not in ("report", "refuse"):
            msg = f"on_cycle must be 'report' or 'refuse', not {on_cycle!r}"
            raise SagaDefinitionError(msg)
        self.on_cycle = on_cycle
        _checks.number("ttl", ttl, error=SagaDefinitionError)
        if ttl <= heartbeat:
            msg = f"ttl ({ttl}) must exceed heartbeat ({heartbeat}): one late beat drops it"
            raise SagaDefinitionError(msg)
        self.heartbeat, self.ttl, self.clock = heartbeat, ttl, clock

    @abstractmethod
    async def publish(self, manifest: Manifest) -> None:
        """Write *manifest*, replacing the one with its key."""

    @abstractmethod
    async def withdraw(self, key: ManifestKey) -> None:
        """Remove the manifest with *key*; nothing happens if there is none."""

    @abstractmethod
    async def stored(self, choreography: str) -> list[Manifest]:
        """Every manifest of *choreography*, live or not."""

    @abstractmethod
    async def publish_observation(self, observation: Observation) -> None:
        """Write what one tracker saw, replacing its previous observation (#753)."""

    @abstractmethod
    async def stored_observations(self, choreography: str) -> list[Observation]:
        """Every observation of *choreography*, live or not."""

    @abstractmethod
    async def publish_definition(self, choreography: Choreography) -> None:
        """Keep *choreography*'s definition, by its digest: the declared view (#753)."""

    @abstractmethod
    async def stored_definitions(self, name: str) -> list[Choreography]:
        """Every definition of choreography *name* published."""

    async def definition(
        self, name: str, manifests: Iterable[Manifest] | None = None
    ) -> Choreography | None:
        """The newest definition a live instance of *name* runs, by version, or ``None``."""
        live = await self.manifests(name) if manifests is None else list(manifests)
        digests = {m.definition_digest for m in live}
        running = [c for c in await self.stored_definitions(name) if c.digest in digests]
        return max(running, key=_version_key, default=None)

    async def observed(self, choreography: str) -> list[ObservedEdge]:
        """The edges the live trackers of *choreography* saw, merged."""
        now = self.clock()
        return merge(o for o in await self.stored_observations(choreography) if o.live(now))

    async def manifests(
        self, choreography: str, *, include_expired: bool = False
    ) -> list[Manifest]:
        """The manifests of *choreography*, sorted by key; only live ones by default."""
        now = self.clock()
        found = await self.stored(choreography)
        kept = [m for m in found if include_expired or m.live(now)]
        return sorted(kept, key=lambda m: m.key)

    async def prune(self, choreography: str) -> int:
        """Remove the expired manifests of *choreography*; return how many."""
        now = self.clock()
        expired = [m for m in await self.stored(choreography) if not m.live(now)]
        for manifest in expired:
            await self.withdraw(manifest.key)
        return len(expired)

    async def close(self) -> None:
        """Release what the registry holds; a storage given to it stays open."""


class InMemoryManifestRegistry(ManifestRegistry):
    """Manifests in this process only: for tests and single-process applications."""

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self._manifests: dict[ManifestKey, Manifest] = {}
        self._observations: dict[tuple[str, str], Observation] = {}
        self._definitions: dict[tuple[str, str], Choreography] = {}

    async def publish(self, manifest: Manifest) -> None:
        self._manifests[manifest.key] = manifest

    async def withdraw(self, key: ManifestKey) -> None:
        self._manifests.pop(key, None)

    async def stored(self, choreography: str) -> list[Manifest]:
        return [m for k, m in self._manifests.items() if k[0] == choreography]

    async def publish_observation(self, observation: Observation) -> None:
        self._observations[(observation.choreography, observation.instance)] = observation

    async def stored_observations(self, choreography: str) -> list[Observation]:
        return [o for k, o in self._observations.items() if k[0] == choreography]

    async def publish_definition(self, choreography: Choreography) -> None:
        self._definitions[(choreography.name, choreography.digest)] = choreography

    async def stored_definitions(self, name: str) -> list[Choreography]:
        return [c for k, c in self._definitions.items() if k[0] == name]


class StorageManifestRegistry(ManifestRegistry):
    """Manifests as reserved records of a ``SagaStorage`` every service shares (#751).

    They are kept in the default tenant's partition, under the saga name
    ``__sagaz_choreography__:<choreography>``, and survive ``cleanup_completed_sagas``
    as every reserved record does.
    """

    def __init__(self, storage: SagaStorage, **settings: Any) -> None:
        super().__init__(**settings)
        self._storage = storage

    @staticmethod
    def record_name(choreography: str) -> str:
        return f"{MANIFEST_RECORD}:{choreography}"

    @classmethod
    def record_id(cls, key: ManifestKey) -> str:
        return ":".join((cls.record_name(key[0]), *key[1:]))

    async def publish(self, manifest: Manifest) -> None:
        with tenant_scope(DEFAULT_TENANT):
            await self._storage.save_saga_state(
                self.record_id(manifest.key),
                self.record_name(manifest.choreography),
                SagaStatus.COMPLETED,
                [],
                manifest.to_dict(),
            )

    async def withdraw(self, key: ManifestKey) -> None:
        with tenant_scope(DEFAULT_TENANT):
            await self._storage.delete_saga_state(self.record_id(key))

    async def stored(self, choreography: str) -> list[Manifest]:
        return [Manifest.from_dict(c) for c in await self._records(self.record_name(choreography))]

    async def publish_observation(self, observation: Observation) -> None:
        name = f"{self.record_name(observation.choreography)}:observed"
        with tenant_scope(DEFAULT_TENANT):
            await self._storage.save_saga_state(
                f"{name}:{observation.instance}",
                name,
                SagaStatus.COMPLETED,
                [],
                observation.to_dict(),
            )

    async def stored_observations(self, choreography: str) -> list[Observation]:
        name = f"{self.record_name(choreography)}:observed"
        return [Observation.from_dict(c) for c in await self._records(name)]

    async def publish_definition(self, choreography: Choreography) -> None:
        name = f"{self.record_name(choreography.name)}:definitions"
        digest = choreography.digest.replace(":", "-")
        with tenant_scope(DEFAULT_TENANT):
            await self._storage.save_saga_state(
                f"{name}:{digest}", name, SagaStatus.COMPLETED, [], choreography.to_dict()
            )

    async def stored_definitions(self, name: str) -> list[Choreography]:
        from sagaz.choreography.protocol import Choreography

        records = await self._records(f"{self.record_name(name)}:definitions")
        return [Choreography.from_dict(data) for data in records]

    async def _records(self, name: str) -> list[dict[str, Any]]:
        """The contexts of the reserved records named *name*."""
        found: list[dict[str, Any]] = []
        with tenant_scope(DEFAULT_TENANT):
            for summary in await self._storage.list_sagas(saga_name=name, limit=100_000):
                state = await self._storage.load_saga_state(summary["saga_id"])
                # A backend may match names by prefix: keep this name's records only.
                if state and state.get("saga_name") == name and state.get("context"):
                    found.append(state["context"])
        return found


def _version_key(choreography: Choreography) -> tuple[int, int, int]:
    major, minor, patch = choreography.version.split("+", 1)[0].split("-", 1)[0].split(".")
    return int(major), int(minor), int(patch)
