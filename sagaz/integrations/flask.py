"""
Flask integration for Sagaz.

Provides:
- SagaFlask extension class
- Middleware for correlation ID propagation
- Webhook blueprint registration (async, fire-and-forget)
- Webhook status tracking
"""

import threading
from typing import TYPE_CHECKING

from sagaz.core.logger import get_logger
from sagaz.integrations import webhook_status as _status
from sagaz.integrations._base import (
    SagaContextManager,
    generate_correlation_id,
)
from sagaz.integrations.webhook_status import (
    build_status_response,
    ensure_listener_registered,
    get_webhook_status,
    load_webhook_status,
    not_found_response,
    process_webhook,
    run_sync,
    webhook_accepted,
)

if TYPE_CHECKING:
    from flask import Flask, Response

logger = get_logger(__name__)

__all__ = [
    "SagaContextManager",
    "SagaFlask",
    "get_logger",
    "get_webhook_status",
]

# The in-process webhook records, shared by the integrations (see webhook_status).
_webhook_tracking = _status._webhook_tracking
_saga_to_webhook = _status._saga_to_webhook
_WebhookStatusListener = _status._WebhookStatusListener


class SagaFlask:
    """
    Flask extension for Sagaz integration.

    Example:
        from flask import Flask
        from sagaz.integrations.flask import SagaFlask

        app = Flask(__name__)
        saga_flask = SagaFlask(app)

        # Register webhook blueprint
        saga_flask.register_webhook_blueprint("/webhooks")
    """

    def __init__(self, app: "Flask | None" = None) -> None:
        self.app = app
        if app is not None:
            self.init_app(app)

    def init_app(self, app: "Flask") -> None:
        """Initialize the extension with a Flask app."""
        self.app = app
        ensure_listener_registered()
        logger.info("Sagaz Flask initialized with webhook status tracking")

        @app.before_request
        def before_request() -> None:
            """Set up saga context for each request."""
            from flask import g, request

            # Get or generate correlation ID
            correlation_id = request.headers.get("X-Correlation-ID")
            if not correlation_id:
                correlation_id = generate_correlation_id()

            g.correlation_id = correlation_id
            SagaContextManager.set("correlation_id", correlation_id)

    def register_webhook_blueprint(self, url_prefix: str = "/webhooks") -> None:
        """
        Register a webhook blueprint for event handling (fire-and-forget).

        Events are processed asynchronously in a background thread.
        The webhook returns immediately with 202 Accepted.

        Args:
            url_prefix: URL prefix for webhook endpoints
        """
        try:
            from flask import Blueprint, jsonify, request
        except ImportError as exc:
            msg = "Flask is required. Install with: pip install flask"
            raise ImportError(msg) from exc

        bp = Blueprint("sagaz_webhooks", __name__, url_prefix=url_prefix)

        @bp.route("/<source>", methods=["POST"])
        def webhook_handler(source: str) -> "tuple[Response, int]":
            """
            Handle incoming webhook events (fire-and-forget).

            Returns immediately with 202 Accepted.
            """
            from sagaz.core.exceptions import IdempotencyKeyMissingInPayloadError

            payload = request.get_json(silent=True) or {}

            # Get or generate correlation ID
            correlation_id = request.headers.get("X-Correlation-ID") or generate_correlation_id()

            # Validate idempotency requirements BEFORE accepting the request
            try:
                from sagaz.core.triggers.registry import TriggerRegistry

                triggers = TriggerRegistry.get_triggers(source)
                for trigger in triggers:
                    metadata = trigger.metadata
                    if metadata.idempotency_key:
                        key_name = (
                            metadata.idempotency_key
                            if isinstance(metadata.idempotency_key, str)
                            else None
                        )
                        if key_name and isinstance(payload, dict) and key_name not in payload:
                            raise IdempotencyKeyMissingInPayloadError(
                                saga_name=trigger.saga_class.__name__,
                                source=source,
                                key_name=key_name,
                                payload_keys=list(payload.keys())
                                if isinstance(payload, dict)
                                else [],
                            )
            except IdempotencyKeyMissingInPayloadError as e:
                return (
                    jsonify(
                        {
                            "status": "rejected",
                            "source": source,
                            "error": "missing_idempotency_key",
                            "message": f"Required field '{e.key_name}' is missing from payload",
                            "details": {
                                "saga": e.saga_name,
                                "required_field": e.key_name,
                                "payload_keys": e.payload_keys,
                            },
                            "help": f"Include '{e.key_name}' in your request payload to ensure idempotent processing",
                        }
                    ),
                    400,
                )

            run_sync(webhook_accepted(correlation_id, source))

            # Fire event in background thread (fire-and-forget)
            def process_in_thread() -> None:
                run_sync(process_webhook(correlation_id, source, payload))

            thread = threading.Thread(target=process_in_thread, daemon=True)
            thread.start()

            return jsonify(
                {
                    "status": "accepted",
                    "source": source,
                    "message": "Event queued for processing",
                    "correlation_id": correlation_id,
                }
            ), 202  # Accepted

        @bp.route("/<source>/status/<correlation_id>", methods=["GET"])
        def webhook_status_handler(
            source: str, correlation_id: str
        ) -> "Response | tuple[Response, int]":
            """
            Check status of a webhook event.

            Returns the current status of event processing.
            """
            record = run_sync(load_webhook_status(correlation_id))
            if record is None:
                return jsonify(not_found_response(correlation_id, source)), 404
            return jsonify(build_status_response(record, correlation_id, source))

        if self.app is None:
            msg = "SagaFlask has no app: pass one to SagaFlask(app) or call init_app(app) first"
            raise RuntimeError(msg)
        self.app.register_blueprint(bp)
