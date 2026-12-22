"""``@forward_recovery``: the handler that decides when a step fails (#570, #974).

Split from :mod:`._steps`, which re-exports both names.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError

F = TypeVar("F", bound=Callable[..., Any])


@dataclass
class ForwardRecoveryMetadata:
    """
    Metadata attached to forward recovery handler functions via decorator.

    Forward recovery handlers are invoked when a step fails after a pivot
    has completed. Instead of rolling back, they decide how to proceed forward.
    """

    for_step: str
    """Name of the step this handles recovery for."""

    max_retries: int = 3
    """Maximum retry attempts if RETRY action returned."""

    timeout_seconds: float = 30.0
    """Handler timeout in seconds."""

    before_pivot: bool = False
    """Also asked when no pivot completed before the step: it may stop the saga (#974)."""

    max_wait: float | None = None
    """With ``before_pivot``: seconds a saga it stopped before a pivot waits for a person;
    then a ``RecoveryWorker`` compensates it. None waits until a person decides."""

    def __post_init__(self) -> None:
        where = f"@forward_recovery({self.for_step!r}):"
        _checks.number(f"{where} max_wait", self.max_wait, optional=True, error=SagaDefinitionError)
        if self.max_wait is not None and not self.before_pivot:
            msg = f"{where} max_wait needs before_pivot=True: only such a stop can be undone"
            raise SagaDefinitionError(msg)


def forward_recovery(
    for_step: str,
    max_retries: int = 3,
    timeout_seconds: float = 30.0,
    *,
    before_pivot: bool = False,
    max_wait: float | None = None,
) -> Callable[[F], F]:
    """
    Decorator to mark a method as forward recovery handler for a step.

    Forward recovery is invoked when a step fails AFTER a pivot has completed.
    Instead of traditional compensation (rollback), the handler decides how
    to proceed forward.

    The handler must return a RecoveryAction enum value:
    - RETRY: Retry the failed step
    - RETRY_WITH_ALTERNATE: Retry with modified parameters
    - SKIP: Skip this step and continue forward
    - MANUAL_INTERVENTION: Escalate to human/manual handling
    - COMPENSATE_PIVOT: Trigger semantic compensation of pivot (rare)

    Args:
        for_step: Name of the step this handles recovery for
        max_retries: Maximum retry attempts if RETRY action returned (default: 3)
        timeout_seconds: Handler timeout (default: 30s)
        before_pivot: Also ask the handler when no pivot completed before the step, so
            it can stop the saga for a person instead of rolling it back. There, only
            RETRY, RETRY_WITH_ALTERNATE and MANUAL_INTERVENTION are usable (#974).
        max_wait: With ``before_pivot``, seconds such a stop waits for a person before a
            ``RecoveryWorker`` compensates it (default: no limit).

    See Also:
        - RecoveryAction: Enum of possible actions to return
        - ADR-023: Pivot/Irreversible Steps documentation
    """

    def decorator(func: F) -> F:
        func._saga_forward_recovery_meta = ForwardRecoveryMetadata(  # type: ignore[attr-defined]
            for_step=for_step,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            before_pivot=before_pivot,
            max_wait=max_wait,
        )
        return func

    return decorator
