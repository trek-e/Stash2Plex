"""GET /library/metadata/{rating_key} — Metadata endpoint."""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from provider.mapper import scene_to_metadata_item
from provider.models import AGENT_ID, MediaContainerResponse
from shared_lib.stash_client import (
    StashClient,
    StashConnectionError,
    StashQueryError,
    StashScene,
    StashSceneNotFound,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def validate_stash_id(value: str, label: str = "ID") -> str:
    """Validate that a Stash ID matches ``^[a-zA-Z0-9_-]+$``, raising 400 otherwise."""
    if not _ID_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label} format")
    return value


def resolve_base_url(request: Request) -> str:
    """Resolve the public base URL from settings.public_url or the incoming request."""
    settings = getattr(request.app.state, "settings", None)
    public_url = getattr(settings, "public_url", "") if settings is not None else ""
    if isinstance(public_url, str) and public_url.strip():
        return public_url.strip().rstrip("/")
    return str(request.base_url).rstrip("/")


def resolve_collection_source(request: Request) -> str:
    """Resolve collection_source from app.state.settings or app.state."""
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and hasattr(settings, "collection_source"):
        return str(settings.collection_source)
    explicit = getattr(request.app.state, "collection_source", None)
    if explicit is not None:
        return str(explicit)
    return "studio"


async def fetch_scene_cached(request: Request, rating_key: str) -> StashScene:
    """Fetch a StashScene by ID from cache or Stash, mapping upstream errors to HTTPException."""
    cache = getattr(request.app.state, "cache", None)
    cache_key = f"meta:{rating_key}"

    if cache is not None:
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if isinstance(cached, StashScene):
            return cached
        if isinstance(cached, dict) and "id" in cached:
            return StashScene.model_validate(cached)

    stash_client: StashClient | None = getattr(request.app.state, "stash_client", None)
    if stash_client is None:
        raise HTTPException(status_code=502, detail="Stash client is not configured")

    semaphore = getattr(request.app.state, "semaphore", None)
    try:
        if semaphore is not None:
            async with semaphore:
                scene = await stash_client.find_scene_by_id(rating_key)
        else:
            scene = await stash_client.find_scene_by_id(rating_key)
    except StashSceneNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (StashConnectionError, StashQueryError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if cache is not None:
        settings = getattr(request.app.state, "settings", None)
        ttl = getattr(settings, "cache_ttl_seconds", 300) if settings is not None else 300
        try:
            cache.set(cache_key, scene.model_dump(), expire=ttl)
        except Exception:
            logger.debug("Failed to write scene to cache", extra={"cache_key": cache_key})

    return scene


@router.get("/library/metadata/{rating_key}")
async def get_metadata(rating_key: str, request: Request) -> JSONResponse:
    """Return Plex MediaContainer metadata for a single Stash scene."""
    validate_stash_id(rating_key, "rating_key")
    scene = await fetch_scene_cached(request, rating_key)

    base_url = resolve_base_url(request)
    collection_source = resolve_collection_source(request)
    item = scene_to_metadata_item(scene, base_url=base_url, collection_source=collection_source)

    container = MediaContainerResponse(
        size=1,
        offset=0,
        totalSize=1,
        identifier=AGENT_ID,
        Metadata=[item],
    )

    return JSONResponse(
        content={"MediaContainer": container.model_dump(by_alias=True, exclude_none=True)}
    )
