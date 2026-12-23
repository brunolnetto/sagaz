"""An engine publishes the manifests of its participants and keeps them fresh (#752).

Given ``registry=``, ``ChoreographyEngine.start()`` publishes one manifest per registered
participant, then a background task refreshes them every ``registry.heartbeat`` seconds:
it publishes participants registered since, and withdraws those unregistered. ``stop()``
withdraws every manifest of the engine. An instance that dies without stopping is
dropped from the map once its manifests' ``ttl`` passed.

A refresh that fails (the storage is down) is logged and retried at the next beat: the
map is an observation of the deployment, never on the path of a handler.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from sagaz.choreography._observed import EdgeRecorder, Observation
from sagaz.choreography.registry import Manifest, ManifestKey, ManifestRegistry
from sagaz.core.exceptions import SagaDefinitionError

if TYPE_CHECKING:
    from datetime import datetime

    from sagaz.choreography._protocol_graph import GraphFinding
    from sagaz.choreography.protocol import Choreography
    from sagaz.choreography.saga import ChoreographedSaga
    from sagaz.choreography.signing import Signing

logger = logging.getLogger("sagaz.choreography")


def default_instance() -> str:
    """This process: host, pid and a random suffix (a restarted pid is a new instance)."""
    host = socket.gethostname().replace(":", "-") or "host"
    return f"{host}-{os.getpid()}-{uuid4().hex[:6]}"


def manifest_of(
    saga: ChoreographedSaga,
    choreography: Choreography,
    service: str,
    instance: str,
    now: datetime,
) -> Manifest:
    """What *saga* declares, as a manifest of *instance* (#751)."""
    from sagaz import __version__

    role = saga._role
    handles = {
        kind: role.handles.get(kind) if role is not None else saga._emits.get(kind)
        for kind in saga._handlers
    }
    return Manifest(
        choreography=choreography.name,
        participant=saga.name,
        service=service,
        instance=instance,
        handles=handles,
        emits=role.emits if role is not None else frozenset(),
        compensates=frozenset(saga._compensators),
        pivots=frozenset(saga._pivots),
        joins=frozenset(join.types for join in saga._joins.all()),
        formerly=tuple(saga.formerly),
        sagaz_version=__version__,
        definition_version=choreography.version,
        definition_digest=choreography.digest,
        started_at=now,
        heartbeat_at=now,
    )


class Manifests:
    """The manifests an engine publishes: its part of the registered map."""

    def __init__(
        self,
        registry: ManifestRegistry | None,
        choreography: Choreography | None,
        service: str | None,
        instance: str | None,
        sagas: Callable[[], Iterable[ChoreographedSaga]],
        signing: Signing | None = None,
    ) -> None:
        self.registry, self._signing = registry, signing
        self.instance = instance or default_instance()
        self._choreography, self._service, self._sagas = choreography, service, sagas
        self._published: dict[ManifestKey, Manifest] = {}
        self._task: asyncio.Task[None] | None = None
        #: Cycles across services the registered map had when this engine started (#753).
        self.cycles: tuple[GraphFinding, ...] = ()
        if registry is not None:
            if choreography is None:
                msg = "registry= publishes the map of a choreography: give choreography="
                raise SagaDefinitionError(msg)
            if not service:
                msg = "registry= needs service=: a manifest says which service runs it"
                raise SagaDefinitionError(msg)

    @property
    def published(self) -> list[Manifest]:
        """The manifests this engine has on the registry now."""
        return list(self._published.values())

    async def start(self) -> None:
        """Publish every participant's manifest, then refresh them in the background."""
        if self.registry is None or self._choreography is None or self._task is not None:
            return
        await self.registry.publish_definition(self._choreography)
        await self.refresh()
        await self._check_cycles(self.registry, self._choreography.name)
        self._task = asyncio.create_task(self._beat(), name="sagaz-choreography-manifests")

    async def stop(self) -> None:
        """Stop refreshing and withdraw every manifest of this engine."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self.registry is None:
            return
        for key in list(self._published):
            try:
                await self.registry.withdraw(key)
            except Exception:  # the map is observation: never fail a stop for it
                logger.exception("could not withdraw the manifest %s", key)
            self._published.pop(key, None)

    async def _check_cycles(self, registry: ManifestRegistry, name: str) -> None:
        """Report, or refuse, a cycle across services that this engine's manifests close."""
        from sagaz.choreography.map import registered_view

        ours = {m.participant for m in self._published.values()}
        view = registered_view(await registry.manifests(name), frozenset())
        self.cycles = tuple(f for f in view.cycles() if ours & set(f.roles))
        if not self.cycles:
            return
        lines = "; ".join(str(f) for f in self.cycles)
        if registry.on_cycle == "refuse":
            await self.stop()
            msg = f"the participants of {name!r} close a cycle across services: {lines}"
            raise SagaDefinitionError(msg)
        logger.error("choreography %r has a cycle across services: %s", name, lines)

    async def refresh(self) -> None:
        """Publish (or refresh) the current participants; withdraw the departed."""
        registry, choreography = self.registry, self._choreography
        if registry is None or choreography is None or self._service is None:
            return
        now = registry.clock()
        current: dict[ManifestKey, Manifest] = {}
        for saga in self._sagas():
            key = (choreography.name, saga.name, self._service, self.instance)
            previous = self._published.get(key)
            started = now if previous is None else previous.started_at
            manifest = manifest_of(saga, choreography, self._service, self.instance, now)
            keys = {} if self._signing is None else self._signing.public_keys(saga.name)
            current[key] = replace(manifest, started_at=started, ttl=registry.ttl, keys=keys)
        for key in set(self._published) - set(current):
            await registry.withdraw(key)
            del self._published[key]
        for key, manifest in current.items():
            await registry.publish(manifest)
            self._published[key] = manifest
        await registry.prune(choreography.name)  # instances that died without stopping

    async def _beat(self) -> None:
        registry = self.registry
        assert registry is not None  # started only with one
        while True:
            await asyncio.sleep(registry.heartbeat)
            try:
                await self.refresh()
            except Exception:  # retried at the next beat
                logger.exception("could not refresh the choreography manifests")


class Observing:
    """A tracker's part of the observed map: it publishes the edges it saw (#753).

    Every ``registry.heartbeat`` seconds, and once more on stop, it writes an
    ``Observation`` of *recorder*'s edges under this tracker's *instance*.
    """

    def __init__(
        self,
        registry: ManifestRegistry | None,
        choreography: Choreography | None,
        instance: str | None,
        recorder: EdgeRecorder,
    ) -> None:
        if registry is not None and choreography is None:
            msg = "registry= publishes the map of a choreography: give choreography="
            raise SagaDefinitionError(msg)
        self.registry, self.recorder = registry, recorder
        self.instance = instance or default_instance()
        self._name = "" if choreography is None else choreography.name
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.registry is not None and self._task is None:
            self._task = asyncio.create_task(self._beat(), name="sagaz-choreography-observed")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        try:
            await self.publish()
        except Exception:  # the map is observation: never fail a stop for it
            logger.exception("could not publish the observed edges")

    async def publish(self) -> None:
        """Write the edges seen so far."""
        registry = self.registry
        if registry is None:
            return
        edges = tuple(self.recorder.edges())
        observation = Observation(self._name, self.instance, edges, registry.clock(), registry.ttl)
        await registry.publish_observation(observation)

    async def _beat(self) -> None:
        registry = self.registry
        assert registry is not None  # started only with one
        while True:
            await asyncio.sleep(registry.heartbeat)
            try:
                await self.publish()
            except Exception:  # retried at the next beat
                logger.exception("could not publish the observed edges")
