"""Gold-layer analytics endpoints for the visualization monitor.

``/api/v1/analytics/<report>`` rebuilds the ``sagaz[analytics]`` pipeline from
the configured saga log (read-only) and returns one Gold query. The analytics
extra is optional: without it the endpoints answer 501 with the install hint, and
without a configured saga log they answer 503. A saga storage alone does not
configure them: it holds no saga runs since 3.0 (docs/releases/migrating-to-3.0.md).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder

#: Public report name → ``SagaQueries`` attribute.
ANALYTICS_REPORTS: dict[str, str] = {
    "summary": "SAGA_SUMMARY",
    "step-latency": "STEP_LATENCY",
    "compensations": "COMPENSATION_EVENTS",
    "lifecycle": "SAGA_LIFECYCLE_MILESTONES",
    "choreography": "CHOREOGRAPHY_SUMMARY",
    "choreography-participants": "CHOREOGRAPHY_PARTICIPANTS",
    "choreography-hops": "CHOREOGRAPHY_HOP_LATENCY",
    "choreography-arrivals": "CHOREOGRAPHY_ARRIVAL_DELAY",
    "choreography-failures": "CHOREOGRAPHY_FAILURES",
    "flows": "FLOW_SUMMARY",
}

NOT_CONFIGURED = (
    "Analytics is not configured. Start the monitor with --saga-log-url (or set "
    "SAGAZ_SAGA_LOG_URL) pointing at the saga log."
)
STORAGE_ONLY = (
    " A saga storage (--storage-url) holds no saga runs since 3.0, so the reports no "
    "longer read it; see docs/releases/migrating-to-3.0.md."
)
NOT_INSTALLED = "Analytics requires the optional extra: pip install 'sagaz[analytics]'"


@asynccontextmanager
async def analytics_storage_lifespan(
    app: FastAPI, url: str | None, log_url: str | None = None
) -> AsyncIterator[None]:
    """Open what *url* (a saga storage) and *log_url* (the saga log) name, for the app's life.

    Reports read only the saga log, where sagas are recorded since 3.0; the storage keeps
    what else sagaz stores, such as the choreography manifests the map reads.
    """
    async with AsyncExitStack() as stack:
        if url is not None:
            from sagaz.core.storage import create_storage_manager

            manager = create_storage_manager(url)
            await manager.initialize()
            stack.push_async_callback(manager.close)
            app.state.analytics_storage = manager
        if log_url is not None:
            from sagaz.core.storage.saga_log import create_saga_log_store

            app.state.analytics_log = await stack.enter_async_context(
                create_saga_log_store(log_url)
            )
        yield


def report_source(app: FastAPI) -> object | None:
    """What reports are built from: the saga log (3.0), or None if not configured."""
    source: object | None = getattr(app.state, "analytics_log", None)
    return source


def _not_configured(app: FastAPI) -> str:
    storage = getattr(app.state, "analytics_storage", None)
    return NOT_CONFIGURED + (STORAGE_ONLY if storage is not None else "")


async def build_report(saga_log: object, report: str) -> dict[str, Any]:
    """Run the pipeline over *saga_log* and return one Gold report."""
    try:
        from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries
    except ImportError as exc:
        raise HTTPException(status_code=501, detail=NOT_INSTALLED) from exc

    with SagaAnalyticsPipeline(saga_log) as pipeline:
        stats = await pipeline.run()
        rows = pipeline.query(getattr(SagaQueries, ANALYTICS_REPORTS[report]))
    return {
        "report": report,
        "rows": jsonable_encoder(rows),
        "sagas_loaded": stats.sagas_loaded,
        "choreography_loaded": stats.choreography_loaded,
        "quality_errors": len(stats.quality_errors),
    }


def register_analytics_routes(app: FastAPI) -> None:
    @app.get("/api/v1/analytics")
    async def analytics_index() -> dict[str, Any]:
        return {
            "reports": sorted(ANALYTICS_REPORTS),
            "configured": report_source(app) is not None,
        }

    @app.get("/api/v1/analytics/{report}")
    async def analytics_report(report: str) -> dict[str, Any]:
        if report not in ANALYTICS_REPORTS:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown report {report!r}; available: {sorted(ANALYTICS_REPORTS)}",
            )
        source = report_source(app)
        if source is None:
            raise HTTPException(status_code=503, detail=_not_configured(app))
        return await build_report(source, report)
