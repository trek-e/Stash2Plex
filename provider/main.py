"""FastAPI application factory for the Stash2Plex provider.

Wires together configuration, structured logging, lifespan management,
route registration, API key authentication, and HTTP request logging middleware.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import diskcache
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from provider import __version__
from provider.config import ProviderSettings, get_settings
from provider.gaps import GapTracker
from provider.logging_config import configure_logging
from provider.routes import gaps, health, images, manifest, match, metadata
from shared_lib.path_mapper import PathMapper, PathRule
from shared_lib.stash_client import StashClient

logger = logging.getLogger(__name__)


def _print_startup_banner(settings: ProviderSettings, stash_ok: bool) -> None:
    """Log the startup banner at info level."""
    reachability = "reachable" if stash_ok else "unreachable"
    rule_count = len(settings.path_rules)

    logger.info(
        "Stash2Plex Provider starting",
        extra={
            "version": __version__,
            "port": settings.provider_port,
            "stash_url": settings.stash_url,
            "stash_reachable": stash_ok,
            "collection_source": settings.collection_source,
            "path_rules_loaded": rule_count,
        },
    )
    logger.info(
        f"Stash2Plex Provider v{__version__} | "
        f"Port: {settings.provider_port} | "
        f"Stash: {settings.stash_url} [{reachability}] | "
        f"Collections: {settings.collection_source} | "
        f"Path rules: {rule_count} loaded"
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """FastAPI lifespan context manager.

    Initializes settings, logging, StashClient, PathMapper, diskcache,
    concurrency semaphore, and GapTracker on startup, and closes resources
    on shutdown.
    """
    settings = get_settings()
    configure_logging(settings.log_level)

    stash_client = StashClient(
        settings.stash_url,
        settings.stash_api_key,
        timeout=settings.stash_timeout_seconds,
    )

    path_mapper = PathMapper([PathRule(**r) for r in settings.path_rules])
    warnings = path_mapper.validate_rules()
    for warning in warnings:
        logger.warning("Path rule validation warning: %s", warning)

    cache: diskcache.Cache | None
    try:
        cache = diskcache.Cache(settings.cache_dir)
    except Exception as exc:
        logger.warning(
            "Failed to initialize disk cache at %s (%s); continuing without cache",
            settings.cache_dir,
            exc,
        )
        cache = None

    stash_reachable = await stash_client.ping()
    if stash_reachable:
        logger.info("Stash reachable", extra={"stash_url": settings.stash_url})
    else:
        logger.info(
            "Stash unreachable — will retry on requests",
            extra={"stash_url": settings.stash_url},
        )

    app.state.settings = settings
    app.state.stash_client = stash_client
    app.state.path_mapper = path_mapper
    app.state.cache = cache
    app.state.semaphore = asyncio.Semaphore(settings.max_concurrent_stash_requests)
    app.state.gap_tracker = GapTracker(settings.gap_history_limit)
    app.state.stash_reachable = stash_reachable
    app.state.start_time = time.monotonic()

    _print_startup_banner(settings, stash_reachable)

    try:
        yield
    finally:
        logger.info("Stash2Plex Provider shutting down")
        await stash_client.close()
        if cache is not None:
            cache.close()


# ── Application factory ──────────────────────────────────────────────────────

app = FastAPI(
    lifespan=lifespan,
    docs_url=None,    # Machine-to-machine API — no Swagger UI
    redoc_url=None,
)

# Route registration
app.include_router(manifest.router)
app.include_router(match.router)
app.include_router(metadata.router)
app.include_router(images.router)
app.include_router(gaps.router)
app.include_router(health.router)


# ── API key authentication middleware ─────────────────────────────────────────

@app.middleware("http")
async def verify_api_key(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
    """Enforce API key authentication when S2P_API_KEY is configured."""
    if request.url.path == "/health":
        return await call_next(request)

    settings = getattr(request.app.state, "settings", None) or get_settings()
    expected = settings.api_key
    if expected:
        provided = request.headers.get("x-api-key") or ""
        if not provided:
            auth = request.headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not hmac.compare_digest(provided, expected):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


# ── Request logging middleware ────────────────────────────────────────────────

@app.middleware("http")
async def log_requests(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
    """Log all incoming requests with method, path, status, and response time."""
    start = time.perf_counter()
    status_code = 500
    try:
        response: Response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000
        logger.info(
            "HTTP request",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": status_code,
                "duration_ms": round(elapsed_ms, 2),
            },
        )


def _normalize_uvicorn_log_level(log_level: str) -> str:
    """Normalize log level for uvicorn (e.g., 'warn' -> 'warning')."""
    normalized = log_level.lower()
    if normalized == "warn":
        return "warning"
    return normalized


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "provider.main:app",
        host=settings.host,
        port=settings.provider_port,
        log_level=_normalize_uvicorn_log_level(settings.log_level),
        access_log=False,  # We handle request logging ourselves
    )
