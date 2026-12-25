"""Run a choreography service's engine for the life of a FastAPI app.

A microservice that takes part in a choreography is one FastAPI app with one
:class:`~sagaz.choreography.ChoreographyEngine`: its participants, its own saga log and a
bus shared with the other services. The engine has to start with the app (so the
service consumes events, relays its outbox and watches its deadlines) and stop with it,
after the app stopped taking requests.

    from fastapi import FastAPI
    from sagaz.integrations.fastapi import choreography_lifespan

    bus = RedisStreamsEventBus(config)
    engine = ChoreographyEngine(bus, choreography=checkout, saga_log="postgresql://...")
    engine.register(Inventory(name="inventory"))

    app = FastAPI(lifespan=choreography_lifespan(engine, bus=bus))

The bus is started and stopped only when it is passed: a bus shared by several engines
in one process belongs to whoever created it. A tracker passed as *tracker* runs with
the engine, for a service that also reports statuses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sagaz.choreography import ChoreographyEngine, ChoreographyTracker
    from sagaz.choreography.events import AbstractEventBus

#: What FastAPI(lifespan=...) takes: the app in, a context manager out.
Lifespan = Callable[[object], AbstractAsyncContextManager[None]]


def choreography_lifespan(
    engine: ChoreographyEngine | None = None,
    *,
    bus: AbstractEventBus | None = None,
    tracker: ChoreographyTracker | None = None,
) -> Lifespan:
    """A lifespan that starts *bus*, *tracker* and *engine*, and stops them in reverse.

    The bus starts first, so the tracker and the engine subscribe to a running bus;
    the engine starts last, so nothing it publishes is missed by the tracker. On
    shutdown each one that started is stopped, even if a later one failed to start
    or to stop. Compose it with an app's own lifespan by entering it inside yours:
    ``async with choreography_lifespan(engine, bus=bus)(app): yield``.
    """
    if engine is None and tracker is None:
        msg = "choreography_lifespan needs an engine, a tracker, or both"
        raise ValueError(msg)

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncIterator[None]:
        async with AsyncExitStack() as running:
            for part in (bus, tracker, engine):
                if part is not None:
                    await part.start()
                    running.push_async_callback(part.stop)
            yield

    return lifespan
