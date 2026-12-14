"""One tracker per partition of correlation ids (#741).

A :class:`~sagaz.choreography.tracker.ChoreographyTracker` subscribes to ``"*"``: one
consumer sees every event of every transaction, which is why "run one tracker" (so that
each transaction is announced once) did not scale out. Here the correlation ids are cut
into *n* partitions, and each tracker owns one: it folds and announces only the
transactions of its partition, so each transaction still has one owner, and its events
reach that owner in the order the bus delivers them.

- :func:`partition_of` maps a correlation id to its partition: a CRC-32 of the id, the
  same in every process and every Python run (``hash()`` is salted per process).
- :class:`PartitionedBus` is a view of a bus that delivers only the events of one
  partition. A tracker built on it is a partition's tracker; the tracker itself is
  unchanged. Events without a correlation id go to partition 0 (a tracker ignores them).
- :class:`PartitionedTrackers` runs *n* such trackers on one bus, in one process, and
  asks the owner of a transaction for its status.

On Kafka, the broker partitions already: the bus keys each message by correlation id,
so trackers that share a consumer group each read some partitions, and need no view.
See ``docs/patterns/choreography.md`` ("Scaling the tracker") for each broker.
"""

from __future__ import annotations

import zlib
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import sagaz.core._checks as _checks
from sagaz.choreography.events import AbstractEventBus, Event, HandlerT

if TYPE_CHECKING:
    from sagaz.choreography.tracker import ChoreographyTracker, TransactionStatus

#: The partition of events that have no correlation id.
KEYLESS_PARTITION = 0


def partition_of(correlation_id: str | None, partitions: int) -> int:
    """The partition, in ``range(partitions)``, that owns *correlation_id*.

    Stable across processes, hosts and restarts, so trackers in different processes
    agree on it. ``None`` or ``""`` (no correlation id) is :data:`KEYLESS_PARTITION`.
    """
    _checks.number("partitions", partitions, integer=True)
    if not correlation_id:
        return KEYLESS_PARTITION
    return zlib.crc32(correlation_id.encode()) % partitions


class PartitionedBus(AbstractEventBus):
    """*bus*, as seen by the owner of partition *partition* of *partitions*.

    A handler subscribed here is called only for the events whose correlation id is in
    the partition (any event type, ``"*"`` included). Publishing goes to *bus* as it
    is. The view has no lifecycle of its own: ``start()`` and ``stop()`` do nothing,
    and *bus* is started and stopped by its owner.

    On a distributed bus, give each partition's tracker its own subscription that
    receives every event (its own Kafka or Redis consumer group, its own RabbitMQ
    queue): the view then drops the others' events before they cost a fold.
    """

    def __init__(self, bus: AbstractEventBus, partition: int, partitions: int) -> None:
        _checks.number("partitions", partitions, integer=True)
        if not 0 <= partition < partitions:
            msg = f"partition must be in range({partitions}), got {partition!r}"
            raise ValueError(msg)
        self.bus = bus
        self.partition = partition
        self.partitions = partitions
        # (event type, handler) -> the filtering handlers subscribed on *bus* for it.
        self._wrapped: dict[tuple[str, HandlerT], list[HandlerT]] = {}

    def owns(self, event: Event) -> bool:
        """Whether *event* belongs to this view's partition."""
        return partition_of(event.saga_id, self.partitions) == self.partition

    def subscribe(self, event_type: str, handler: HandlerT) -> None:
        async def owned(event: Event) -> None:
            if self.owns(event):
                await handler(event)

        self._wrapped.setdefault((event_type, handler), []).append(owned)
        self.bus.subscribe(event_type, owned)

    def unsubscribe(self, event_type: str, handler: HandlerT) -> None:
        wrapped = self._wrapped.get((event_type, handler))
        if not wrapped:
            return  # not subscribed here: a silent no-op, as on the buses
        self.bus.unsubscribe(event_type, wrapped.pop())
        if not wrapped:
            del self._wrapped[(event_type, handler)]

    async def publish(self, event: Event) -> None:
        await self.bus.publish(event)

    def handler_count(self, event_type: str) -> int:
        return sum(len(found) for (kind, _), found in self._wrapped.items() if kind == event_type)

    def __repr__(self) -> str:
        return f"PartitionedBus({self.bus!r}, partition={self.partition}/{self.partitions})"


class PartitionedTrackers:
    """*partitions* trackers on *bus*, each owning one partition of the correlation ids.

    Each takes the tracker's own arguments (*options*: ``storage``, ``saga_log``,
    ``completion_events``, ``listeners``…), so they share a store and listeners. Each
    transaction is observed, and announced to the listeners, by its owner alone.

    Parameters
    ----------
    bus:
        The bus every tracker observes, through its :class:`PartitionedBus`.
    partitions:
        How many trackers (at least 1).
    """

    def __init__(self, bus: AbstractEventBus, partitions: int, **options: Any) -> None:
        from sagaz.choreography.tracker import ChoreographyTracker

        _checks.number("partitions", partitions, integer=True)
        self.partitions = partitions
        self.trackers: list[ChoreographyTracker] = [
            ChoreographyTracker(PartitionedBus(bus, index, partitions), **options)
            for index in range(partitions)
        ]

    def owner(self, correlation_id: str) -> ChoreographyTracker:
        """The tracker that owns *correlation_id*."""
        return self.trackers[partition_of(correlation_id, self.partitions)]

    async def start(self) -> None:
        for tracker in self.trackers:
            await tracker.start()

    async def stop(self) -> None:
        await _stop_all(self.trackers)

    async def status(self, correlation_id: str) -> TransactionStatus | None:
        """The status of *correlation_id*, from its owner (current tenant scope)."""
        return await self.owner(correlation_id).status(correlation_id)


async def _stop_all(trackers: Iterable[ChoreographyTracker]) -> None:
    """Stop every tracker, even if one fails to; the first error is raised after."""
    error: BaseException | None = None
    for tracker in trackers:
        try:
            await tracker.stop()
        except Exception as exc:  # the others still drain their listeners
            error = error or exc
    if error is not None:
        raise error
