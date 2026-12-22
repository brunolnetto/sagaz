"""
Metadata dataclasses and decorator functions for saga step definitions.

This module contains the internal building blocks used by the decorator API:
- :class:`StepMetadata` — attached to ``@step``/``@action`` decorated methods
- :class:`CompensationMetadata` — attached to ``@compensate`` decorated methods
- :class:`ForwardRecoveryMetadata` — attached to ``@forward_recovery`` decorated methods
- :func:`step` / ``action`` — decorator to mark a method as a saga step
- :func:`compensate` — decorator to mark a method as a compensation
- :func:`forward_recovery` — decorator to mark a method as a forward-recovery handler
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.execution.graph import CompensationType
from sagaz.core.retry import RetryPolicy

#: A step's idempotency key (#569): a format string over the saga context, or a function of it.
StepKey = str | Callable[[dict[str, Any]], str]


#: ``@compensate(when=)``: undo a step that completed (default), or one that started (#968).
COMPLETED, STARTED = "completed", "started"


def check_when(where: str, when: object) -> None:
    """Refuse a ``when`` that is neither ``"completed"`` nor ``"started"`` (#968)."""
    _checks.one_of(f"{where}: when", when, (COMPLETED, STARTED), error=SagaDefinitionError)


def check_retry(where: str, retry: object, max_retries: object) -> None:
    """Refuse a ``retry=`` that is no ``RetryPolicy``, or a second ``max_retries`` (#973)."""
    _checks.instance(
        f"{where}: retry", retry, RetryPolicy, optional=True, error=SagaDefinitionError
    )
    if isinstance(retry, RetryPolicy) and retry.max_retries is not None and max_retries is not None:
        msg = f"{where}: give max_retries or retry=RetryPolicy(max_retries=...), not both"
        raise SagaDefinitionError(msg)


# Type for saga step functions
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])

# Hook type definitions
OnEnterHook = Callable[[dict[str, Any], str], Awaitable[None] | None]
OnSuccessHook = Callable[[dict[str, Any], str, Any], Awaitable[None] | None]
OnFailureHook = Callable[[dict[str, Any], str, Exception], Awaitable[None] | None]
OnCompensateHook = Callable[[dict[str, Any], str], Awaitable[None] | None]
OnExitHook = Callable[[dict[str, Any], str], Awaitable[None] | None]


@dataclass
class StepMetadata:
    """Metadata attached to step functions via decorator."""

    name: str
    depends_on: list[str] = field(default_factory=list)
    aggregate_type: str | None = None
    event_type: str | None = None
    timeout_seconds: float | None = None
    max_retries: int | None = None
    description: str | None = None
    # Lifecycle hooks
    on_enter: OnEnterHook | None = None
    on_success: OnSuccessHook | None = None
    on_failure: OnFailureHook | None = None
    on_exit: OnExitHook | None = None
    # v1.3.0: Pivot support
    pivot: bool = False
    """If True, marks this step as a point of no return (irreversible)."""
    region: str | None = None
    """Region whose workers run this step and its compensation (ADR-034); None = local."""
    idempotency_key: StepKey | None = None
    """What makes the step's effect unique (#569): a format string filled from the saga
    context, or a function of the context. Per tenant, a key runs once across sagas."""
    retry: RetryPolicy | None = None
    """How the step is retried (#973); None: backoff, permanent errors and retry_after."""

    def __post_init__(self) -> None:
        """Refuse what cannot be right where the step is declared (#729)."""
        check_retry(f"step {self.name!r}", self.retry, self.max_retries)
        error = SagaDefinitionError
        _checks.text("a step's name", self.name, error=error)
        where = f"step {self.name!r}:"
        self.depends_on = _checks.texts(f"{where} depends_on", self.depends_on, error=error)
        _checks.number(f"{where} timeout_seconds", self.timeout_seconds, optional=True, error=error)
        _checks.number(
            f"{where} max_retries",
            self.max_retries,
            inclusive=True,
            integer=True,
            optional=True,
            error=error,
        )


@dataclass
class CompensationMetadata:
    """Metadata attached to compensation functions via decorator."""

    for_step: str
    depends_on: list[str] = field(default_factory=list)
    compensation_type: CompensationType = CompensationType.MECHANICAL
    timeout_seconds: float = 30.0
    max_retries: int = 3
    description: str | None = None
    # Lifecycle hook for compensation
    on_compensate: OnCompensateHook | None = None
    retry_backoff_base: float | None = None
    """First wait between retries; None: ``SagaConfig.compensation_backoff_base`` (#970)."""
    retry_max_delay: float | None = None
    """Longest wait between retries; None: ``SagaConfig.compensation_max_delay`` (#970)."""
    when: str = COMPLETED
    """``"completed"``: undo a step that completed; ``"started"``: one attempted (#968)."""

    def __post_init__(self) -> None:
        """Refuse a wait that cannot be right where the compensation is declared (#970)."""
        check_when(f"@compensate({self.for_step!r})", self.when)
        for setting in ("retry_backoff_base", "retry_max_delay"):
            _checks.number(
                f"@compensate({self.for_step!r}): {setting}",
                getattr(self, setting),
                inclusive=True,
                optional=True,
                error=SagaDefinitionError,
            )


def step(
    name: str,
    depends_on: list[str] | None = None,
    aggregate_type: str | None = None,
    event_type: str | None = None,
    timeout_seconds: float | None = None,
    max_retries: int | None = None,
    description: str | None = None,
    on_enter: OnEnterHook | None = None,
    on_success: OnSuccessHook | None = None,
    on_failure: OnFailureHook | None = None,
    on_exit: OnExitHook | None = None,
    pivot: bool = False,
    region: str | None = None,
    idempotency_key: StepKey | None = None,
    retry: RetryPolicy | None = None,
) -> Callable[[F], F]:
    """
    Decorator to mark a method as a saga step.

    Args:
        name: Unique identifier for this step
        depends_on: List of step names that must complete before this step
        aggregate_type: Event aggregate type (for outbox pattern)
        event_type: Event type (for outbox pattern)
        timeout_seconds: Timeout of each attempt (default: ``SagaConfig.default_timeout``,
            60 s unless configured)
        max_retries: Retries after the first attempt fails, with exponential backoff
            (default: ``SagaConfig.default_max_retries``, 3 unless configured)
        description: Human-readable description
        on_enter: Hook called before step execution (ctx, step_name) -> None
        on_success: Hook called after success (ctx, step_name, result) -> None
        on_failure: Hook called on failure (ctx, step_name, error) -> None
        pivot: If True, marks this step as a point of no return (v1.3.0).
               Once completed, ancestor steps become tainted and cannot be
               rolled back. Use for irreversible actions like payment charges.
        region: Run the step and its compensation on the workers of this region
               (ADR-034), for data residency or latency. ``None`` runs it locally.
        idempotency_key: What makes the step's effect unique, for a step that calls an
               API that is not idempotent (#569): a format string filled from the saga
               context (``"charge-{order_id}"``) or a function of the context. Per
               tenant, a key runs once across sagas: a later step with it reuses the
               stored result, and one held by an unfinished run fails with
               ``StepInDoubtError``.
        retry: A ``RetryPolicy`` (#973): errors not to retry, a slow phase, the waits.
               Its ``max_retries`` and *max_retries* cannot both be given.

    Example:
        >>> class OrderSaga(Saga):
        ...     @step(name="reserve_inventory")
        ...     async def reserve(self, ctx):
        ...         return {"reservation_id": "RES-123"}
        ...
        ...     @step(name="charge_payment", depends_on=["reserve_inventory"], pivot=True)
        ...     async def charge(self, ctx):
        ...         # PIVOT: Once this completes, reserve_inventory cannot be rolled back
        ...         return {"charge_id": "CHG-456"}
    """

    def decorator(func: F) -> F:
        # Store metadata on the function
        func._saga_step_meta = StepMetadata(  # type: ignore[attr-defined]
            name=name,
            depends_on=depends_on or [],
            aggregate_type=aggregate_type,
            event_type=event_type,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            description=description or f"Execute {name}",
            on_enter=on_enter,
            on_success=on_success,
            on_failure=on_failure,
            on_exit=on_exit,
            pivot=pivot,
            region=region,
            idempotency_key=idempotency_key,
            retry=retry,
        )
        return func

    return decorator


def compensate(
    for_step: str,
    compensation_type: CompensationType = CompensationType.MECHANICAL,
    timeout_seconds: float = 30.0,
    max_retries: int = 3,
    description: str | None = None,
    on_compensate: OnCompensateHook | None = None,
    retry_backoff_base: float | None = None,
    retry_max_delay: float | None = None,
    when: str = COMPLETED,
) -> Callable[[F], F]:
    """
    Decorator to mark a method as compensation for a step.

    Compensation functions are called when a saga fails and needs to
    undo previously completed steps.

    Compensation dependencies are automatically derived from the forward
    action dependencies and reversed by the compensation graph.

    Args:
        for_step: Name of the step this compensates
        compensation_type: Type of compensation (MECHANICAL, SEMANTIC, MANUAL)
        timeout_seconds: Compensation timeout (default: 30s)
        max_retries: Maximum retry attempts (default: 3)
        description: Human-readable description
        on_compensate: Hook called when compensation runs (ctx, step_name) -> None
        retry_backoff_base: First wait between retries, doubled after each; default
            ``SagaConfig.compensation_backoff_base`` (0.5 s) (#970)
        retry_max_delay: Longest wait between retries; default
            ``SagaConfig.compensation_max_delay`` (30 s)
        when: ``"completed"`` (default) undoes the step once it completed. ``"started"``
            undoes it once an attempt ran, also when it raised, timed out or was
            cancelled (#968): the compensation must then be idempotent, do nothing when
            the effect never happened, and find it without the step's result (an id
            known beforehand, such as an idempotency key built from the context).

    Example:
        >>> @compensate("charge_payment", on_compensate=publish_refund_event)
        ... async def refund(self, ctx):
        ...     await PaymentService.refund(ctx["charge_id"])
    """

    def decorator(func: F) -> F:
        func._saga_compensation_meta = CompensationMetadata(  # type: ignore[attr-defined]
            for_step=for_step,
            depends_on=[],  # No longer used - dependencies derived from forward actions
            compensation_type=compensation_type,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            description=description or f"Compensate {for_step}",
            on_compensate=on_compensate,
            retry_backoff_base=retry_backoff_base,
            retry_max_delay=retry_max_delay,
            when=when,
        )
        return func

    return decorator


# =============================================================================
# v1.3.0: Forward Recovery Decorator
# =============================================================================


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


# Public alias matching original API
action = step


@dataclass
class SagaStepDefinition:
    """
    Complete definition of a saga step with its compensation.

    Used internally to track step and compensation pairs.

    Extended in v1.3.0 with pivot support.
    """

    step_id: str
    forward_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]
    compensation_fn: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    depends_on: list[str] = field(default_factory=list)
    compensation_depends_on: list[str] = field(default_factory=list)
    compensation_type: CompensationType = CompensationType.MECHANICAL
    aggregate_type: str | None = None
    event_type: str | None = None
    timeout_seconds: float | None = None
    """None: ``SagaConfig.default_timeout`` (60 s unless configured)."""
    compensation_timeout_seconds: float = 30.0
    compensation_max_retries: int = 3
    """Retries of a failing compensation (``@compensate(max_retries=)``), with backoff."""
    compensation_backoff_base: float | None = None
    """None: ``SagaConfig.compensation_backoff_base`` (#970)."""
    compensation_max_delay: float | None = None
    """None: ``SagaConfig.compensation_max_delay`` (#970)."""
    compensation_when: str = COMPLETED
    """``"started"``: the compensation also undoes a step that was attempted (#968)."""
    max_retries: int | None = None
    """None: ``SagaConfig.default_max_retries`` (3 unless configured)."""
    description: str | None = None
    # Lifecycle hooks
    on_enter: OnEnterHook | None = None
    on_success: OnSuccessHook | None = None
    on_failure: OnFailureHook | None = None
    on_exit: OnExitHook | None = None
    on_compensate: OnCompensateHook | None = None
    # v1.3.0: Pivot support
    pivot: bool = False
    """If True, marks this step as a point of no return (irreversible)."""
    # v2.0.0: Region affinity (ADR-034)
    region: str | None = None
    """Region whose workers run this step and its compensation; None = local."""
    idempotency_key: StepKey | None = None
    """What makes the step's effect unique per tenant, across sagas (#569)."""
    retry: RetryPolicy | None = None
    """How the step is retried (#973)."""
