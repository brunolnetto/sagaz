"""Decorator collection and registration for saga steps.

Handles discovery and registration of @step, @compensate, and @forward_recovery
decorated methods from a saga class.
"""

from collections.abc import Awaitable, Iterator
from typing import TYPE_CHECKING, Any, Protocol

from sagaz.core.decorators._members import declared_names
from sagaz.core.decorators._steps import (
    CompensationMetadata,
    ForwardRecoveryMetadata,
    StepMetadata,
)
from sagaz.core.decorators._validation import check_dependencies
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.logger import get_logger

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga

logger = get_logger(__name__)


class _StepMethod(Protocol):
    """A bound method decorated with ``@step`` or ``@action``."""

    _saga_step_meta: StepMetadata

    def __call__(self, ctx: dict[str, Any], /) -> Awaitable[dict[str, Any] | None]: ...


class _CompensationMethod(Protocol):
    """A bound method decorated with ``@compensate``."""

    __name__: str
    _saga_compensation_meta: CompensationMetadata

    def __call__(self, ctx: dict[str, Any], /) -> Awaitable[None]: ...


class DecoratorCollectionManager:
    """Manages collection of decorated methods from saga instances."""

    def __init__(self, saga: "Saga") -> None:
        """Initialize manager with saga instance.

        Args:
            saga: The Saga instance to collect decorators from
        """
        self.saga = saga

    def collect_all(self) -> None:
        """Collect all decorated methods into saga step definitions.

        This is a three-pass process:
        1. Collect decorated step methods (@step, @action)
        2. Attach compensation methods (@compensate)
        3. Collect forward recovery handlers (@forward_recovery)
        """
        self._collect_step_methods()
        self._attach_compensations()
        self._collect_forward_recovery_handlers()
        if self.saga._steps:  # an unknown dependency or a cycle, when the saga is created
            check_dependencies(self.saga._steps)

    def _decorated(self, marker: str) -> Iterator[Any]:
        """The saga's methods that carry *marker*, bound, whatever they are named (#656).

        A decorator states the intent: a step method may be private (``_charge``). The
        marker is looked up on the class, so no property of the instance is evaluated;
        only dunder names are skipped. They come in the order they are written in, base
        classes first (#1127).
        """
        cls = type(self.saga)
        for name in declared_names(cls):
            if hasattr(getattr(cls, name, None), marker):
                yield getattr(self.saga, name)

    def _collect_step_methods(self) -> None:
        """First pass: collect all step methods.

        Scans the saga instance for methods decorated with @step or @action.
        """
        for attr in self._decorated("_saga_step_meta"):
            self._register_step_from_decorator(attr)

    def _register_step_from_decorator(self, method: _StepMethod) -> None:
        """Register a step from a decorated method.

        Args:
            method: A method decorated with @step or @action
        """
        from sagaz.core.decorators import SagaStepDefinition

        meta: StepMetadata = method._saga_step_meta
        step_def = SagaStepDefinition(
            step_id=meta.name,
            forward_fn=method,
            depends_on=meta.depends_on.copy(),
            aggregate_type=meta.aggregate_type,
            event_type=meta.event_type,
            timeout_seconds=meta.timeout_seconds,
            max_retries=meta.max_retries,
            description=meta.description,
            on_enter=meta.on_enter,
            on_success=meta.on_success,
            on_failure=meta.on_failure,
            on_exit=meta.on_exit,
            pivot=meta.pivot,
            region=meta.region,
            idempotency_key=meta.idempotency_key,
            retry=meta.retry,
        )
        if meta.name in self.saga._step_registry:
            msg = f"two steps are named {meta.name!r}: step names must be unique"
            raise SagaDefinitionError(msg)
        if meta.saga is not None:  # the step runs a saga as a node (#712)
            from sagaz.core.decorators._nodes import node_step

            step_def.forward_fn, step_def.compensation_fn = node_step(
                self.saga, meta.name, method, meta.saga
            )
            step_def.compensation_max_retries = 0  # the child retries its own compensations
        self.saga._steps.append(step_def)
        self.saga._step_registry[meta.name] = step_def

    def _attach_compensations(self) -> None:
        """Second pass: attach compensations to steps.

        Scans the saga instance for methods decorated with @compensate and
        attaches them to their corresponding steps.
        """
        for attr in self._decorated("_saga_compensation_meta"):
            self._attach_compensation_to_step(attr)

    def _attach_compensation_to_step(self, method: _CompensationMethod) -> None:
        """Attach a compensation method to its corresponding step.

        Args:
            method: A method decorated with @compensate

        Compensation dependencies are automatically derived from forward action
        dependencies. The step's depends_on list is used.
        """
        meta: CompensationMetadata = method._saga_compensation_meta
        step_name = meta.for_step
        if step_name not in self.saga._step_registry:
            msg = (
                f"@compensate({step_name!r}) on {method.__name__}() names no step; "
                f"steps: {sorted(self.saga._step_registry)}"
            )
            raise SagaDefinitionError(msg)
        step = self.saga._step_registry[step_name]
        if step.compensation_fn is not None:
            msg = f"step {step_name!r} has two @compensate methods"
            raise SagaDefinitionError(msg)
        step.compensation_fn = method
        step.compensation_max_retries = meta.max_retries
        # Compensation dependencies are derived from forward dependencies (step.depends_on)
        # No need to set step.compensation_depends_on - it's ignored
        step.compensation_type = meta.compensation_type
        step.compensation_timeout_seconds = meta.timeout_seconds
        step.compensation_backoff_base = meta.retry_backoff_base
        step.compensation_max_delay = meta.retry_max_delay
        step.compensation_when = meta.when
        step.on_compensate = meta.on_compensate

    def _collect_forward_recovery_handlers(self) -> None:
        """Third pass: collect forward recovery handlers.

        Scans the saga instance for methods decorated with @forward_recovery.
        """
        for attr in self._decorated("_saga_forward_recovery_meta"):
            meta: ForwardRecoveryMetadata = attr._saga_forward_recovery_meta
            if meta.for_step not in self.saga._step_registry:
                msg = (
                    f"@forward_recovery({meta.for_step!r}) on {attr.__name__}() names no step; "
                    f"steps: {sorted(self.saga._step_registry)}"
                )
                raise SagaDefinitionError(msg)
            self.saga._forward_recovery_handlers[meta.for_step] = attr
            logger.debug(f"Registered forward recovery handler for step: {meta.for_step}")
