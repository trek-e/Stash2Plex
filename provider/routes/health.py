"""GET /health — Health status endpoint.

Returns current provider status including version, uptime, Stash reachability,
pull-only mode, collection source, and recorded gap count.
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from provider import __version__
from provider.config import get_settings

router = APIRouter()
logger = logging.getLogger(__name__)

# Module-level start time — records when the module was imported (proxy for app start)
_start_time = time.time()


def _resolve_collection_source(request: Request) -> str:
    """Resolve collection_source from app.state or settings with a safe fallback."""
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and hasattr(settings, "collection_source"):
        return str(settings.collection_source)
    explicit = getattr(request.app.state, "collection_source", None)
    if explicit is not None:
        return str(explicit)
    try:
        return get_settings().collection_source
    except SystemExit:
        return "studio"


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    """Return provider health status."""
    uptime_seconds = int(time.time() - _start_time)

    # stash_reachable is set by the lifespan on app.state
    stash_reachable: bool = bool(getattr(request.app.state, "stash_reachable", False))
    status = "healthy" if stash_reachable else "degraded"

    gap_tracker = getattr(request.app.state, "gap_tracker", None)
    gaps_recorded: int = gap_tracker.count() if gap_tracker is not None else 0

    return JSONResponse(
        content={
            "status": status,
            "version": __version__,
            "uptime_seconds": uptime_seconds,
            "stash_reachable": stash_reachable,
            "mode": "pull-only",
            "collection_source": _resolve_collection_source(request),
            "gaps_recorded": gaps_recorded,
        }
    )
