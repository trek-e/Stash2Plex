"""POST /library/metadata/matches — Match endpoint (Phase 24 stub).

Returns an empty matches list. Full implementation in Phase 25.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from provider.models import MediaContainerResponse
from provider.routes.manifest import AGENT_ID

router = APIRouter()
logger = logging.getLogger(__name__)


_LOG_ALLOWLIST = ("type", "title", "year", "filename", "guid", "manual")
_MAX_LOG_VALUE_LEN = 200


@router.post("/library/metadata/matches")
async def match(request: Request) -> JSONResponse:
    """Return an empty match result (stub — Phase 25 will implement real matching)."""
    try:
        body = await request.json()
    except Exception:
        body = {}

    if not isinstance(body, dict):
        body = {}

    log_fields: dict[str, object] = {}
    for key in _LOG_ALLOWLIST:
        if key in body:
            val = body[key]
            # 'filename' is a reserved LogRecord attribute in Python's logging module
            out_key = "media_filename" if key == "filename" else key
            if isinstance(val, str):
                log_fields[out_key] = val[:_MAX_LOG_VALUE_LEN]
            elif isinstance(val, (int, float, bool)) or val is None:
                log_fields[out_key] = val
    if "media_filename" not in log_fields:
        log_fields["media_filename"] = "<unknown>"

    logger.info(
        "Match request received",
        extra=log_fields,
    )

    container = MediaContainerResponse(
        size=0,
        offset=0,
        totalSize=0,
        identifier=AGENT_ID,
        Metadata=[],
    )

    return JSONResponse(
        content={"MediaContainer": container.model_dump(by_alias=True)}
    )
