"""``/api/v1/choreographies/{name}/map``: the map of a choreography, for the monitor (#754).

It reads the manifests and observed edges in the monitor's saga storage
(``--storage-url``), as ``sagaz choreography map`` does, and answers the map as JSON,
or one view as a Mermaid flowchart.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse

NOT_CONFIGURED = (
    "The choreography map needs the saga storage: start the monitor with --storage-url "
    "(or set SAGAZ_STORAGE_URL) pointing at the storage the engines publish to."
)


def register_choreography_routes(app: FastAPI) -> None:
    @app.get("/api/v1/choreographies/{name}/map", response_model=None)
    async def choreography_map(
        name: str, view: str = "registered", format: str = "json"
    ) -> dict[str, Any] | PlainTextResponse:
        from sagaz.choreography.map import VIEWS, load_map
        from sagaz.choreography.registry import StorageManifestRegistry

        storage = app.state.analytics_storage
        if storage is None:
            raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
        if format not in ("json", "mermaid") or view not in VIEWS:
            detail = f"format is json or mermaid, view one of {list(VIEWS)}"
            raise HTTPException(status_code=400, detail=detail)
        registry = StorageManifestRegistry(getattr(storage, "saga", storage))
        found = await load_map(registry, name)
        if format == "json":
            return found.to_dict()
        shown = found.view(view)
        if shown is None:
            raise HTTPException(status_code=404, detail=f"{name!r} has no {view} view")
        return PlainTextResponse(shown.to_mermaid())
