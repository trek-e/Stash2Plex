"""Image endpoints for metadata posters/backgrounds and Stash image proxying."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from provider.mapper import scene_to_images
from provider.models import AGENT_ID, MediaContainerResponse
from provider.routes.metadata import (
    fetch_scene_cached,
    resolve_base_url,
    validate_stash_id,
)
from shared_lib.stash_client import (
    StashClient,
    StashConnectionError,
    StashQueryError,
    StashSceneNotFound,
)

router = APIRouter()


async def _proxy_stash_image(request: Request, stash_path: str) -> Response:
    """Fetch an image from Stash and return it with public caching headers."""
    stash_client: StashClient | None = getattr(request.app.state, "stash_client", None)
    if stash_client is None:
        raise HTTPException(status_code=502, detail="Stash client is not configured")

    semaphore = getattr(request.app.state, "semaphore", None)
    try:
        if semaphore is not None:
            async with semaphore:
                data, content_type = await stash_client.fetch_image(stash_path)
        else:
            data, content_type = await stash_client.fetch_image(stash_path)
    except StashSceneNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (StashConnectionError, StashQueryError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/library/metadata/{rating_key}/images")
async def get_metadata_images(rating_key: str, request: Request) -> JSONResponse:
    """Return Plex MediaContainer image list for a given Stash scene."""
    validate_stash_id(rating_key, "rating_key")
    scene = await fetch_scene_cached(request, rating_key)

    base_url = resolve_base_url(request)
    imgs = scene_to_images(scene, base_url=base_url)

    container = MediaContainerResponse(
        size=len(imgs),
        offset=0,
        totalSize=len(imgs),
        identifier=AGENT_ID,
        Image=imgs,
    )

    return JSONResponse(
        content={"MediaContainer": container.model_dump(by_alias=True, exclude_none=True)}
    )


@router.get("/proxy/images/scene/{scene_id}")
async def proxy_scene_image(scene_id: str, request: Request) -> Response:
    """Proxy a Stash scene screenshot to Plex."""
    validate_stash_id(scene_id, "scene_id")
    return await _proxy_stash_image(request, f"/scene/{scene_id}/screenshot")


@router.get("/proxy/images/performer/{performer_id}")
async def proxy_performer_image(performer_id: str, request: Request) -> Response:
    """Proxy a Stash performer portrait to Plex."""
    validate_stash_id(performer_id, "performer_id")
    return await _proxy_stash_image(request, f"/performer/{performer_id}/image")
