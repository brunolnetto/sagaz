"""
Logging shared by the outbox worker modules.

Every worker helper module logs under the ``sagaz.core.outbox.worker`` logger.
Root logging is configured only when the worker runs as its own process
(:func:`configure_worker_logging`, called by ``worker.main``): importing sagaz
must never change the host application's logging.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sagaz.core.outbox._worker_settings import WorkerProcessSettings

log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logger = logging.getLogger("sagaz.core.outbox.worker")

_TEXT_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


class JsonLogFormatter(logging.Formatter):
    """One JSON object per record: ``timestamp``, ``level``, ``logger``, ``message``.

    The keys are those of ``SagaJsonFormatter``, so one log pipeline reads both; an
    exception adds ``exception`` with its formatted traceback.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_worker_logging(settings: WorkerProcessSettings | None = None) -> None:
    """Configure root logging from ``LOG_LEVEL`` and ``LOG_FORMAT`` (#943).

    For the standalone worker process; *settings* defaults to the environment's.
    """
    if settings is None:
        from sagaz.core.outbox._worker_settings import WorkerProcessSettings

        settings = WorkerProcessSettings.from_env()
    handler = logging.StreamHandler()
    if settings.log_format == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter(_TEXT_FORMAT))
    logging.basicConfig(level=settings.level, handlers=[handler], force=True)
