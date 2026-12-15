"""The choreography stamp on events, and the major it is compared by (#758, ADR-044).

An engine bound to a blueprint (``choreography=``) stamps every event its participants
publish, business and control events alike, with ``"<name>@<version>"`` of that
blueprint, for example ``"checkout@1.2.0"``. A participant that receives an event stamped
with **its own choreography's name** and **another major** reports it: a warning, once per
participant, producer and major, and ``sagaz_choreography_version_mismatch_total``. The
event is still handled: refusing events during a rollout would turn a warning into an
outage. A different minor or patch is a normal rollout and is not reported; an event
without a stamp (an older producer, or one without a blueprint) is handled as before.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

import sagaz.choreography._protocol_checks as checks

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.choreography.events import Event

logger = logging.getLogger("sagaz.choreography")

VERSION_MISMATCHES: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    VERSION_MISMATCHES = Counter(
        "sagaz_choreography_version_mismatch_total",
        "Events stamped with another major of the receiving participant's choreography",
        ["participant", "source", "major"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    VERSION_MISMATCHES = None

#: ``(participant, source, major)`` already warned about (bounded).
_REPORTED: set[tuple[str, str | None, int]] = set()
_REPORTED_LIMIT = 1_000


def stamp(name: str, version: str) -> str:
    """The stamp of a blueprint: ``"<name>@<version>"``."""
    return f"{name}@{version}"


def parse(value: object) -> tuple[str, int] | None:
    """``(name, major)`` of a stamp, or ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    name, at, version = value.rpartition("@")  # a version has no "@", a name may
    match = checks.SEMVER.fullmatch(version) if at and name else None
    return None if match is None else (name, int(match.group(1)))


def stamped(own: str | None, event: Event) -> Event:
    """*event* carrying the stamp *own* of its publisher's blueprint (unchanged without)."""
    if own is None or event.choreography == own:
        return event
    return replace(event, choreography=own)


def mismatch(participant: str, own: str | None, event: Event) -> bool:
    """True if *event* is stamped with another major of *participant*'s choreography.

    Logged once per participant, producer (``source``) and major, and counted each time.
    """
    mine, theirs = parse(own), parse(event.choreography)
    if mine is None or theirs is None or mine[0] != theirs[0] or mine[1] == theirs[1]:
        return False
    if VERSION_MISMATCHES is not None:
        VERSION_MISMATCHES.labels(participant, event.source or "", str(theirs[1])).inc()
    key = (participant, event.source, theirs[1])
    if key not in _REPORTED and len(_REPORTED) < _REPORTED_LIMIT:
        _REPORTED.add(key)
        logger.warning(
            "%s (%s) received %r stamped %s from %r: another major of the choreography. "
            "Every live participant must share the major; the event is handled anyway",
            participant,
            own,
            event.event_type,
            event.choreography,
            event.source,
        )
    return True
