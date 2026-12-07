"""POST /library/metadata/matches — 4-stage match endpoint.

Matches Plex media requests against Stash scenes using:
  1. Direct GUID lookup (score 100)
  2. Full path mapping via plex_library_roots + PathMapper (score 100)
  3. Filename basename lookup (score 85)
  4. Title / year search fallback (score 80 exact title+year, 70 otherwise)
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
from typing import Any, Awaitable, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from provider.models import (
    AGENT_ID,
    MediaContainerResponse,
    MetadataItem,
    build_guid,
    parse_guid,
)
from shared_lib.stash_client import (
    StashClientError,
    StashConnectionError,
    StashScene,
    StashSceneNotFound,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_LOG_ALLOWLIST = ("type", "title", "year", "filename", "guid", "manual")
_MAX_LOG_VALUE_LEN = 200
_DEFAULT_CACHE_TTL = 300

T = TypeVar("T")


def _get_base_url(request: Request, settings: Any) -> str:
    """Compute the provider's external base URL from settings or request."""
    public_url = getattr(settings, "public_url", "") if settings is not None else ""
    if public_url:
        return str(public_url).rstrip("/")
    return str(request.base_url).rstrip("/")


def _parse_year(value: Any) -> int | None:
    """Safely parse a year value from int or numeric string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _extract_scene_year(date_str: str | None) -> int | None:
    """Extract a 4-digit integer year from a Stash date string (YYYY-MM-DD)."""
    if not date_str or len(date_str) < 4:
        return None
    prefix = date_str[:4]
    if prefix.isdigit():
        return int(prefix)
    return None


def _clean_str(value: Any) -> str | None:
    """Return a stripped non-empty string or None."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


async def _call_stash(semaphore: asyncio.Semaphore | None, coro: Awaitable[T]) -> T:
    """Execute a Stash client coroutine, bounded by semaphore when present."""
    if semaphore is not None:
        async with semaphore:
            return await coro
    return await coro


def _cache_set(cache: Any, key: str, value: Any, ttl: int) -> None:
    """Store a value in cache with TTL, tolerating simple mock caches."""
    try:
        cache.set(key, value, expire=ttl)
    except TypeError:
        cache.set(key, value)


def _collect_plex_roots(settings: Any, path_mapper: Any) -> list[str]:
    """Collect deduplicated Plex library roots from settings and path_mapper rules."""
    roots: list[str] = []
    seen: set[str] = set()

    def _add(root: Any) -> None:
        if isinstance(root, str):
            cleaned = root.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                roots.append(cleaned)

    if settings is not None:
        for root in getattr(settings, "plex_library_roots", None) or []:
            _add(root)

    if path_mapper is not None:
        rules = getattr(path_mapper, "rules", None)
        if rules is None:
            rules = getattr(path_mapper, "_rules", None)
        for rule in rules or []:
            _add(getattr(rule, "plex_library_root", ""))

    return roots


def _build_candidate_plex_paths(filename: str, roots: list[str]) -> list[str]:
    """Build candidate full Plex paths from configured roots and filename."""
    candidates: list[str] = []
    seen: set[str] = set()
    norm_filename = filename.replace("\\", "/")

    def _add(path: str) -> None:
        if path and path not in seen:
            seen.add(path)
            candidates.append(path)

    for root in roots:
        norm_root = root.replace("\\", "/").rstrip("/")
        if norm_filename.startswith(norm_root + "/") or norm_filename == norm_root:
            _add(norm_filename)
        else:
            _add(f"{norm_root}/{norm_filename.lstrip('/')}")

    if not roots:
        _add(filename)
    else:
        _add(filename)

    return candidates


def _scene_to_metadata_item(
    scene: StashScene,
    score: int,
    base_url: str,
    fallback_title: str = "",
) -> MetadataItem:
    """Convert a StashScene and match score into a Plex MetadataItem."""
    thumb = f"{base_url}/proxy/images/scene/{scene.id}" if scene.screenshot_url else None
    return MetadataItem(
        ratingKey=scene.id,
        key=f"/library/metadata/{scene.id}",
        guid=build_guid(scene.id),
        type="movie",
        title=scene.title or fallback_title or f"Scene {scene.id}",
        year=_extract_scene_year(scene.date),
        originallyAvailableAt=scene.date or None,
        thumb=thumb,
        score=score,
    )


def _score_title_candidate(scene: StashScene, title: str, year: int | None) -> int:
    """Score a Stage 4 title/year search candidate."""
    exact_title = scene.title.strip().lower() == title.strip().lower()
    if not exact_title:
        return 70
    if year is None:
        return 80
    scene_year = _extract_scene_year(scene.date)
    return 80 if scene_year == year else 70


@router.post("/library/metadata/matches")
async def match(request: Request) -> JSONResponse:
    """Match a Plex media item against Stash using a 4-stage lookup pipeline."""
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

    logger.info("Match request received", extra=log_fields)

    title = _clean_str(body.get("title"))
    guid = _clean_str(body.get("guid"))
    filename = _clean_str(body.get("filename"))
    year = _parse_year(body.get("year"))
    manual = body.get("manual")

    stash_client = getattr(request.app.state, "stash_client", None)
    path_mapper = getattr(request.app.state, "path_mapper", None)
    settings = getattr(request.app.state, "settings", None)
    semaphore = getattr(request.app.state, "semaphore", None)
    cache = getattr(request.app.state, "cache", None)
    gap_tracker = getattr(request.app.state, "gap_tracker", None)

    cache_key = f"match:{guid}:{filename}:{title}:{year}:{manual}"
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return JSONResponse(content=cached)

    if stash_client is None:
        logger.warning("Match requested but stash_client is not configured")
        return JSONResponse(
            status_code=502,
            content={"detail": "Stash client not configured"},
        )

    base_url = _get_base_url(request, settings)
    basename = posixpath.basename(filename.replace("\\", "/")) if filename else ""
    scored_scenes: list[tuple[StashScene, int]] = []

    try:
        # Stage 1: Direct GUID lookup (score 100)
        scene_id = parse_guid(guid)
        if scene_id:
            try:
                scene = await _call_stash(
                    semaphore, stash_client.find_scene_by_id(scene_id)
                )
                scored_scenes = [(scene, 100)]
            except StashSceneNotFound:
                pass

        # Stage 2: Full path mapping via plex_library_roots + PathMapper (score 100)
        if not scored_scenes and filename and path_mapper is not None:
            roots = _collect_plex_roots(settings, path_mapper)
            candidates = _build_candidate_plex_paths(filename, roots)
            seen_stash_paths: set[str] = set()
            for candidate in candidates:
                mapped_path = path_mapper.plex_to_stash(candidate)
                if not mapped_path or mapped_path in seen_stash_paths:
                    continue
                seen_stash_paths.add(mapped_path)
                scenes = await _call_stash(
                    semaphore, stash_client.find_scenes_by_path(mapped_path)
                )
                if scenes:
                    scored_scenes = [(s, 100) for s in scenes]
                    break

        # Stage 3: Filename basename lookup (score 85)
        if not scored_scenes and basename:
            scenes = await _call_stash(
                semaphore, stash_client.find_scenes_by_filename(basename)
            )
            if scenes:
                scored_scenes = [(s, 85) for s in scenes]

        # Stage 4: Title / year search fallback (score 80 or 70)
        if not scored_scenes and title:
            scenes = await _call_stash(
                semaphore, stash_client.search_scenes(title, year=year)
            )
            if scenes:
                scored_scenes = [
                    (s, _score_title_candidate(s, title, year)) for s in scenes
                ]
                scored_scenes.sort(key=lambda pair: pair[1], reverse=True)

    except StashConnectionError as exc:
        logger.warning("Stash connection error during match", extra={"error": str(exc)})
        if gap_tracker is not None:
            gap_tracker.record(
                title=title or "",
                filename=filename or "",
                guid=guid or "",
                reason="stash_connection_error",
            )
        return JSONResponse(
            status_code=502,
            content={"detail": f"Upstream Stash error: {exc}"},
        )
    except StashClientError as exc:
        logger.warning("Stash client error during match", extra={"error": str(exc)})
        if gap_tracker is not None:
            gap_tracker.record(
                title=title or "",
                filename=filename or "",
                guid=guid or "",
                reason="stash_error",
            )
        return JSONResponse(
            status_code=502,
            content={"detail": f"Upstream Stash error: {exc}"},
        )

    if not scored_scenes:
        if gap_tracker is not None:
            gap_tracker.record(
                title=title or "",
                filename=filename or "",
                guid=guid or "",
                reason="no_match",
            )
        empty_container = MediaContainerResponse(
            size=0,
            offset=0,
            totalSize=0,
            identifier=AGENT_ID,
            Metadata=[],
        )
        empty_payload = {
            "MediaContainer": empty_container.model_dump(by_alias=True, exclude_none=True)
        }
        if cache is not None:
            ttl = (
                getattr(settings, "cache_ttl_seconds", _DEFAULT_CACHE_TTL)
                if settings is not None
                else _DEFAULT_CACHE_TTL
            )
            _cache_set(cache, cache_key, empty_payload, ttl)
        return JSONResponse(content=empty_payload)

    items = [
        _scene_to_metadata_item(scene, score, base_url, fallback_title=basename)
        for scene, score in scored_scenes
    ]
    container = MediaContainerResponse(
        size=len(items),
        offset=0,
        totalSize=len(items),
        identifier=AGENT_ID,
        Metadata=items,
    )
    payload = {"MediaContainer": container.model_dump(by_alias=True, exclude_none=True)}
    if cache is not None:
        ttl = (
            getattr(settings, "cache_ttl_seconds", _DEFAULT_CACHE_TTL)
            if settings is not None
            else _DEFAULT_CACHE_TTL
        )
        _cache_set(cache, cache_key, payload, ttl)

    return JSONResponse(content=payload)
