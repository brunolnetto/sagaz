"""Arrival delay of the events a participant receives (#750, docs/reference/time-axes.md).

The arrival delay of one hop is ``recorded_at - created_at``: when this participant
recorded the delivery, on its clock, minus the event time, on the publisher's. It is
observed once per delivery the participant claims and then handles or refuses, with
the same outcome as ``sagaz_choreography_events_total``:

- a duplicate, refused by the delivery's claim (deduplicated by ``event_id``), is not
  observed again;
- control events (``choreography.compensate``, ``choreography.pivoted``) and events the
  participant does not handle are not observed: it neither acts on them nor refuses them.

Because the two times come from different clocks, the delay includes clock skew and can
be negative. A Prometheus histogram has no negative buckets, so a negative delay is
observed as 0 and also counted in ``sagaz_choreography_arrivals_skewed_total``, labelled
by the publisher (``source``): the histogram's count stays the number of deliveries, and
the counter says how many of its zeros are a publisher's clock running ahead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.choreography._lateness import Arrival
    from sagaz.choreography.events import Event

#: From a few milliseconds (in-process) to an hour (a consumer catching up on a backlog).
ARRIVAL_DELAY_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    300.0,
    900.0,
    3600.0,
)

CHOREOGRAPHY_ARRIVAL_DELAY: prometheus_client.Histogram | None
CHOREOGRAPHY_ARRIVALS_SKEWED: prometheus_client.Counter | None

try:
    from prometheus_client import Counter, Histogram

    CHOREOGRAPHY_ARRIVAL_DELAY = Histogram(
        "sagaz_choreography_arrival_delay_seconds",
        "Event time to the participant's recording time, per delivery (negative as 0)",
        ["participant", "event_type", "outcome"],
        buckets=ARRIVAL_DELAY_BUCKETS,
    )
    CHOREOGRAPHY_ARRIVALS_SKEWED = Counter(
        "sagaz_choreography_arrivals_skewed_total",
        "Deliveries recorded before their event time: the publisher's clock is ahead",
        ["participant", "source"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    CHOREOGRAPHY_ARRIVAL_DELAY = CHOREOGRAPHY_ARRIVALS_SKEWED = None


def observe(participant: str, event: Event, outcome: str, seen: Arrival) -> None:
    """Observe *event*'s arrival delay at *participant*, whose delivery ended in *outcome*."""
    seconds = seen.delay.total_seconds()
    if seconds < 0 and CHOREOGRAPHY_ARRIVALS_SKEWED is not None:
        CHOREOGRAPHY_ARRIVALS_SKEWED.labels(participant, event.source or "").inc()
    if CHOREOGRAPHY_ARRIVAL_DELAY is not None:
        CHOREOGRAPHY_ARRIVAL_DELAY.labels(participant, event.event_type, outcome).observe(
            max(seconds, 0.0)
        )
