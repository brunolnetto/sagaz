"""What the engine built from a URL, and so closes when it stops (#767).

A participant state or saga log given as a URL is created by the engine: the caller
holds no reference to it and cannot close it, so ``ChoreographyEngine.stop()`` does.
One given as an object belongs to the caller, who closes it; the engine never does.
"""

from __future__ import annotations

import logging
from typing import Protocol, TypeVar

logger = logging.getLogger("sagaz.choreography")


class Closable(Protocol):
    async def close(self) -> None: ...


C = TypeVar("C", bound=Closable)


class Owned:
    """Resources the engine created, closed in the reverse order of creation."""

    def __init__(self) -> None:
        self.items: list[Closable] = []

    def add(self, item: C) -> C:
        self.items.append(item)
        return item

    async def close(self) -> None:
        """Close each one; a failure is logged and the others are still closed.

        The resources stay listed: a store reconnects if the engine starts again,
        and closing a closed store does nothing, so ``stop()`` may run twice.
        """
        for item in reversed(self.items):
            try:
                await item.close()
            except Exception:
                logger.exception("Could not close %r", item)
