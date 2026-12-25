"""
FastAPI integration for Sagaz.

Provides:
- Lifespan hooks for saga initialization (composable)
- Middleware for correlation ID propagation
- Background saga task runner
- Webhook router factory for event triggers (async, fire-and-forget)
- Webhook status tracking
- A lifespan that runs a choreography service's engine with the app
"""

from typing import TYPE_CHECKING

from sagaz.core.logger import get_logger
from sagaz.integrations import webhook_status as _status
from sagaz.integrations._base import (
    SagaContextManager,
    generate_correlation_id,
    get_correlation_id,
)
from sagaz.integrations._fastapi_choreography import choreography_lifespan
from sagaz.integrations._webhook_responses import missing_idempotency_key
from sagaz.integrations.webhook_status import (
    build_status_response,
    ensure_listener_registered,
    get_webhook_status,
    load_webhook_status,
    not_found_response,
    process_webhook,
    webhook_accepted,
)

if TYPE_CHECKING:
    from fastapi import APIRouter

logger = get_logger(__name__)

# The in-process webhook records, shared by the integrations (see webhook_status).
_webhook_tracking = _status._webhook_tracking
_saga_to_webhook = _status._saga_to_webhook
_WebhookStatusListener = _status._WebhookStatusListener

__all__ = [
    "SagaContextManager",
    "choreography_lifespan",
    "create_webhook_router",
    "generate_correlation_id",
    "get_correlation_id",
    "get_logger",
    "get_webhook_status",
    "sagaz_shutdown",
    "sagaz_startup",
]


async def sagaz_startup() -> None:
    """
    Sagaz startup hook. Call this in your application's lifespan.

    Example:
        @asynccontextmanager
        async def lifespan(app: FastAPI):
            await sagaz_startup()
            # ... your other startup code ...
            yield
            # ... your cleanup code ...
            await sagaz_shutdown()
    """
    ensure_listener_registered()
    logger.info("Sagaz initialized with webhook status tracking")


async def sagaz_shutdown() -> None:
    """
    Sagaz shutdown hook. Call this in your application's lifespan.
    """
    logger.info("Sagaz shutdown complete")


def create_webhook_router(url_prefix: str = "/webhooks") -> "APIRouter":
    """
    Create a FastAPI router for webhook event handling.

    The router exposes a POST endpoint that accepts JSON payloads
    and fires events via sagaz.core.triggers.fire_event().

    Events are processed asynchronously (fire-and-forget). The webhook
    returns immediately with "accepted" status.

    Args:
        url_prefix: URL prefix for webhook endpoints

    Returns:
        APIRouter instance

    Example:
        from fastapi import FastAPI
        from sagaz.integrations.fastapi import create_webhook_router

        app = FastAPI()
        app.include_router(create_webhook_router("/webhooks"))

        # Now POST /webhooks/stripe with JSON body will fire event "stripe"
    """
    try:
        from fastapi import APIRouter, BackgroundTasks, Request
        from fastapi.responses import JSONResponse
    except ImportError as exc:
        msg = "FastAPI is required for this integration. Install with: pip install fastapi"
        raise ImportError(msg) from exc

    router = APIRouter(prefix=url_prefix, tags=["webhooks"])

    @router.post("/{source}")
    async def webhook_handler(
        source: str, request: Request, background_tasks: BackgroundTasks
    ) -> JSONResponse:
        """
        Handle incoming webhook events (fire-and-forget).

        The event is processed asynchronously in the background.
        Returns immediately with 202 Accepted.
        """
        try:
            payload = await request.json()
        except Exception:
            payload = {}

        # Get or generate correlation ID
        correlation_id = request.headers.get("X-Correlation-ID") or generate_correlation_id()

        rejection = missing_idempotency_key(source, payload)
        if rejection is not None:
            return JSONResponse(status_code=400, content=rejection)

        await webhook_accepted(correlation_id, source)
        background_tasks.add_task(process_webhook, correlation_id, source, payload)

        return JSONResponse(
            status_code=202,  # Accepted
            content={
                "status": "accepted",
                "source": source,
                "message": "Event queued for processing",
                "correlation_id": correlation_id,
            },
        )

    @router.get("/{source}/status/{correlation_id}")
    async def webhook_status_handler(source: str, correlation_id: str) -> JSONResponse:
        """
        Check status of a webhook event.

        Returns the current status of event processing.
        """
        record = await load_webhook_status(correlation_id)
        if record is None:
            return JSONResponse(status_code=404, content=not_found_response(correlation_id, source))
        return JSONResponse(content=build_status_response(record, correlation_id, source))

    return router
