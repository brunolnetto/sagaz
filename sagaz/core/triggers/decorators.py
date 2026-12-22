from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError

# Type for decorated function
F = TypeVar("F", bound=Callable[..., Any])


@dataclass
class TriggerMetadata:
    """Metadata for a saga trigger definition."""

    source: str
    config: dict[str, Any]

    # Optional concurrency controls (#972, #976): shared through the saga storage
    max_concurrent: int | None = None
    rate_limit: float | None = None  # sagas started per second
    rate_limit_max_wait: float = 60.0  # longest an event waits for its start

    # Idempotency
    idempotency_key: str | Callable[[Any], str] | None = None

    def __post_init__(self) -> None:
        """Refuse a limit that cannot be right, where the trigger is declared."""
        where = f"@trigger(source={self.source!r})"
        _checks.number(
            f"{where}: max_concurrent",
            self.max_concurrent,
            integer=True,
            optional=True,
            minimum=1,
            inclusive=True,
            error=SagaDefinitionError,
        )
        _checks.number(
            f"{where}: rate_limit", self.rate_limit, optional=True, error=SagaDefinitionError
        )
        _checks.number(
            f"{where}: rate_limit_max_wait",
            self.rate_limit_max_wait,
            inclusive=True,
            error=SagaDefinitionError,
        )


def trigger(
    source: str,
    *,
    max_concurrent: int | None = None,
    rate_limit: float | None = None,
    rate_limit_max_wait: float = 60.0,
    idempotency_key: str | Callable[[Any], str] | None = None,
    **kwargs: Any,
) -> Callable[[F], F]:
    """
    Decorator to mark a Saga method as an event trigger (transformer).

    The decorated method receives an event and must return a context dict
    to start the saga, or None to ignore the event.

    Args:
        source: The source identifier (e.g., "kafka", "cron", "webhook", "manual")
        max_concurrent: Most sagas this trigger's events run at once, across every process
            on the saga storage. An event over it is skipped and logged, not queued; a slot
            is freed when its saga ends, or when its process died and the lease expired.
        rate_limit: Most sagas this trigger starts per second, across every process on the
            saga storage. Events over it wait for their turn.
        rate_limit_max_wait: The longest an event waits for its turn (seconds, default 60);
            past it the event is refused and logged.
        With the default in-memory storage both limits hold per process. When the storage
        fails, they hold: the event starts no saga.
        idempotency_key: Key or function to derive unique ID for event deduplication
        **kwargs: Source-specific configuration (e.g., topic="orders", schedule="@daily")

    Example:
        @trigger(source="kafka", topic="orders.created")
        def on_order(self, event):
            return {"order_id": event.id}
    """

    def decorator(func: F) -> F:
        # Cast to Any to allow setting arbitrary attributes
        fn_any: Any = func
        fn_any._trigger_metadata = TriggerMetadata(
            source=source,
            config=kwargs,
            max_concurrent=max_concurrent,
            rate_limit=rate_limit,
            rate_limit_max_wait=rate_limit_max_wait,
            idempotency_key=idempotency_key,
        )
        return func

    return decorator
