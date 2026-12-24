import asyncio
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import sagaz.core.triggers._limits as _limits
from sagaz.core.config import get_config
from sagaz.core.exceptions import (
    IdempotencyKeyMissingInPayloadError,
)
from sagaz.core.logger import get_logger
from sagaz.core.triggers._limits import Held
from sagaz.core.triggers.decorators import TriggerMetadata
from sagaz.core.triggers.registry import RegisteredTrigger, TriggerRegistry

if TYPE_CHECKING:
    from sagaz.core.storage.base import SagaStorage
    from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots

logger = get_logger(__name__)


class TriggerEngine:
    """
    Engine for processing events and triggering sagas.

    Handles:
    - Trigger lookup
    - Payload transformation
    - Concurrency control
    - Idempotency checks
    - Saga execution
    """

    def __init__(self) -> None:
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @property
    def storage(self) -> "SagaStorage | None":
        return get_config().storage

    async def fire(self, source: str, payload: Any) -> list[str]:
        """
        Fire an event to trigger registered sagas.

        Args:
            source: Source identifier (e.g. "webhook", "kafka")
            payload: The event data

        Returns:
            List of started (or existing) saga IDs.

        Raises:
            IdempotencyKeyMissingInPayloadError: If trigger requires idempotency key
                but payload is missing it (configuration error).
        """
        triggers = TriggerRegistry.get_triggers(source)

        if not triggers:
            logger.debug(f"No triggers registered for source '{source}'")
            return []

        logger.info(f"Processing event from '{source}' for {len(triggers)} triggers")

        results = await asyncio.gather(
            *[self._process_trigger(t, payload) for t in triggers], return_exceptions=True
        )

        # Check for configuration errors and re-raise them
        for result in results:
            if isinstance(result, IdempotencyKeyMissingInPayloadError):
                raise result

        # Filter out None and exceptions (only transient errors remain)
        return [r for r in results if isinstance(r, str)]

    async def _process_trigger(self, trigger: RegisteredTrigger, payload: Any) -> str | None:
        """Process a single trigger. Returns saga_id if started or exists, None otherwise."""
        saga_class = trigger.saga_class
        method_name = trigger.method_name
        metadata: TriggerMetadata = trigger.metadata

        try:
            # 1. Transform payload to context
            context = await self._run_transformer(saga_class, method_name, payload)
            if not self._is_valid_context(context, saga_class, method_name):
                return None

            # 2. (Removed IdempotencyKeyRequiredError raise)
            # High-value operations are now only warned at registration time via registry.
            # Execution continues regardless; it's the developer's responsibility to configure
            # idempotency_key based on business logic.

            # 3. Get or generate saga ID
            saga_id, is_new = await self._resolve_saga_id(metadata, payload, saga_class)
            if saga_id is None:
                return None

            # If saga already exists (idempotent), return the ID without running
            if not is_new:
                return saga_id

            # 4. The limits (#972, #976): wait for the rate, take a concurrency slot
            admitted, held = await self._admit(trigger)
            if not admitted:
                return None

            # 5. Run saga
            if context is None:
                context = {}
            await self._run_saga(saga_class, saga_id, context, held)
            return saga_id

        except Exception as e:
            # Re-raise configuration errors - these should fail fast
            if isinstance(e, IdempotencyKeyMissingInPayloadError):
                raise

            # Log and swallow transient errors
            logger.exception(f"Error processing trigger {saga_class.__name__}.{method_name}: {e}")
            return None

    def _is_valid_context(self, context: object, saga_class: type[Any], method_name: str) -> bool:
        """Check if transformer returned valid context."""
        if context is None:
            return False
        if not isinstance(context, dict):
            logger.warning(
                f"Trigger {saga_class.__name__}.{method_name} returned non-dict context. Ignoring."
            )
            return False
        return True

    def _detect_high_value_operation(self, context: dict) -> list[str]:
        """
        Detect if context indicates a high-value operation.

        Checks for:
        - Financial keywords: amount, price, payment, charge, refund, transaction
        - Numeric values >= 100.0

        Returns:
            List of detected high-value fields (empty if not high-value)
        """
        financial_keywords = {
            "amount",
            "price",
            "payment",
            "charge",
            "refund",
            "transaction",
            "total",
            "balance",
        }

        detected = []
        for key, value in context.items():
            # Check field names
            if key.lower() in financial_keywords or (
                isinstance(value, (int, float)) and value >= 100.0
            ):
                detected.append(key)

        return detected

    async def _resolve_saga_id(
        self, metadata: TriggerMetadata, payload: Any, saga_class: type[Any]
    ) -> tuple[str | None, bool]:
        """
        Resolve saga ID with idempotency check.

        Returns:
            Tuple of (saga_id, is_new) where:
            - saga_id is the ID (derived or generated)
            - is_new is True if saga should be created, False if already exists
            Returns (None, False) on error
        """
        saga_id = self._derive_saga_id(metadata, payload, saga_class)

        if saga_id:
            # Check if already exists
            if await self._check_idempotency(saga_id, saga_class):
                logger.info(f"Idempotent skip: Saga {saga_id} already exists.")
                return (saga_id, False)  # Return ID but mark as existing
        else:
            saga_id = str(uuid.uuid4())

        return (saga_id, True)

    async def _admit(self, trigger: RegisteredTrigger) -> tuple[bool, Held | None]:
        """Wait for the trigger's rate and take its slot; ``(False, None)`` if refused."""
        store: TriggerSlots = self.storage or _limits.per_process_store()
        key = f"{trigger.saga_class.__name__}.{trigger.method_name}"
        try:
            await _limits.wait_for_rate(store, key, trigger.metadata)
            return True, await _limits.take_slot(store, key, trigger.metadata)
        except _limits.Refused:
            return False, None

    async def _run_transformer(
        self, saga_class: type[Any], method_name: str, payload: object
    ) -> dict | None:
        """Run the transformer method (sync or async)."""
        saga_instance = saga_class()
        transformer = getattr(saga_instance, method_name)

        if asyncio.iscoroutinefunction(transformer):
            result = await transformer(payload)
            return dict(result) if result is not None else None
        result = transformer(payload)
        return dict(result) if result is not None else None

    def _derive_saga_id(
        self, metadata: TriggerMetadata, payload: Any, saga_class: type[Any]
    ) -> str | None:
        """Derive deterministic Saga ID if idempotency key logic is provided."""
        key_logic = metadata.idempotency_key

        if not key_logic:
            return None

        key_str = self._extract_key_value(key_logic, payload)

        if not key_str:
            # Developer declared idempotency_key but payload is missing it - FAIL LOUDLY
            from sagaz.core.exceptions import IdempotencyKeyMissingInPayloadError

            key_name = key_logic if isinstance(key_logic, str) else "<callable>"
            payload_keys = list(payload.keys()) if isinstance(payload, dict) else []
            raise IdempotencyKeyMissingInPayloadError(
                saga_name=saga_class.__name__,
                source=metadata.source,
                key_name=key_name,
                payload_keys=payload_keys,
            )

        return str(uuid.uuid5(uuid.NAMESPACE_DNS, key_str))

    def _extract_key_value(self, key_logic: str | Callable[[Any], str], payload: Any) -> str | None:
        """Extract the idempotency key value from payload."""
        if isinstance(key_logic, str):
            return self._extract_string_key(key_logic, payload)
        if callable(key_logic):
            return self._extract_callable_key(key_logic, payload)
        return None

    def _extract_string_key(self, key: str, payload: Any) -> str | None:
        """Extract key from payload using string key."""
        if isinstance(payload, dict):
            value = payload.get(key)
            if value is None:
                # Field explicitly declared but missing - this is an error
                return None
        elif hasattr(payload, key):
            value = getattr(payload, key)
        else:
            return None

        return str(value) if value is not None else None

    def _extract_callable_key(self, func: Callable[[Any], str], payload: Any) -> str | None:
        """Extract key using callable."""
        try:
            result = func(payload)
            return str(result) if result is not None else None
        except Exception as e:
            logger.error(f"Error calculating idempotency key: {e}")
            return None

    async def _check_idempotency(self, saga_id: str, saga_class: type[Any]) -> bool:
        """Whether a run with this id already exists, in the saga log it records on."""
        try:
            store = saga_class()._resume_engine()._log_store()
            return store is not None and await store.log.get_transaction(saga_id) is not None
        except Exception as e:
            logger.warning(f"Saga log error during idempotency check: {e}")
            return False

    async def _run_saga(
        self, saga_class: type[Any], saga_id: str, context: dict, held: Held | None = None
    ) -> None:
        """Create and run saga instance in background.

        Uses create_task to run the saga asynchronously so that:
        1. fire_event returns immediately with the saga_id
        2. Concurrency control can work (check running sagas)
        3. Multiple events can be processed in parallel
        """
        saga_instance = saga_class()

        async def run() -> object:
            try:
                return await saga_instance.run(context, saga_id=saga_id)
            finally:
                if held is not None:  # the slot is given back however the saga ends
                    await held.release()

        # Run in background - don't await completion
        task = asyncio.create_task(run())
        self._background_tasks.add(task)

        def _handle_task_done(t: asyncio.Task[Any]) -> None:
            """Handle task completion and cleanup."""
            self._background_tasks.discard(t)
            # Retrieve exception to prevent "Task exception was never retrieved" warning
            # The saga already logged and handled compensation, so we just silently consume it
            try:
                t.result()
            except Exception:
                pass  # Expected for failed sagas - already logged and compensated

        task.add_done_callback(_handle_task_done)


# Singleton instance
_engine = TriggerEngine()


async def fire_event(source: str, payload: Any) -> list[str]:
    """Fire an event to trigger registered sagas."""
    return await _engine.fire(source, payload)
