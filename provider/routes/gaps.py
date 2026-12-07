"""GET /gaps and DELETE /gaps — Unmatched media gap inspection and management endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/gaps")
async def get_gaps(
    request: Request,
    limit: int = Query(default=100, ge=0),
) -> JSONResponse:
    """Return recorded unmatched-media gaps."""
    gap_tracker = getattr(request.app.state, "gap_tracker", None)
    if gap_tracker is None:
        return JSONResponse(content={"count": 0, "gaps": []})

    gaps = gap_tracker.list_gaps(limit=limit)
    return JSONResponse(
        content={
            "count": len(gaps),
            "gaps": [gap.model_dump() for gap in gaps],
        }
    )


@router.delete("/gaps")
async def delete_gaps(request: Request) -> JSONResponse:
    """Clear all recorded unmatched-media gaps."""
    gap_tracker = getattr(request.app.state, "gap_tracker", None)
    cleared = gap_tracker.clear() if gap_tracker is not None else 0
    return JSONResponse(content={"cleared": cleared})
