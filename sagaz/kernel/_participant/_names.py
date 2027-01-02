"""The event types and outcomes a participant's kernel names (3.x's, ``choreography.events``).

The kernel imports nothing outside itself, so it spells them here;
``tests/unit/kernel_participant`` checks that they are 3.x's.
"""

from __future__ import annotations

COMPENSATE = "choreography.compensate"
COMPENSATED = "choreography.compensated"
PIVOTED = "choreography.pivoted"
STOPPED = "choreography.stopped"
RESUME, RESOLVE = "choreography.resume", "choreography.resolve"
RESUMED, RESOLVED = "choreography.resumed", "choreography.resolved"
RECOVERY_REFUSED = "choreography.recovery_refused"

#: The control events a participant acts on itself: no handler runs for them (3.x's
#: ``_control.ACTED``). ``COMPENSATED`` is a control event too, but a business path one.
ACTED = frozenset(
    {COMPENSATE, PIVOTED, STOPPED, RESUME, RESOLVE, RESUMED, RESOLVED, RECOVERY_REFUSED}
)

#: The outcomes of a refused event (``Observe``).
DUPLICATE = "duplicate"
AFTER_COMPENSATION = "after_compensation"
AFTER_COMPLETION = "after_completion"
LATE = "late"

#: ``reason`` of the compensations the participant asks for.
LATE_EVENT = "late event"
DEADLINE_EXCEEDED = "deadline exceeded"
JOIN_INCOMPLETE = "join incomplete"
