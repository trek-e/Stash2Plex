"""
shared_lib.stash_client — Async GraphQL & image client for Stash.

Provides typed Pydantic models, URL normalization, and an async httpx-based
client for querying Stash scenes and fetching scene/performer images.
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, Field

log = logging.getLogger("shared_lib.stash_client")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class StashClientError(Exception):
    """Base exception for all StashClient errors."""


class StashConnectionError(StashClientError):
    """Raised on network, timeout, or 5xx server errors."""


class StashQueryError(StashClientError):
    """Raised on GraphQL errors, invalid responses, or 4xx HTTP errors."""


class StashSceneNotFound(StashClientError):
    """Raised when a requested scene or image resource is not found (404 / null)."""


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class StashFile(BaseModel):
    id: str = ""
    path: str = ""
    basename: str = ""


class StashStudio(BaseModel):
    id: str = ""
    name: str = ""


class StashPerformer(BaseModel):
    id: str = ""
    name: str = ""
    image_path: str | None = None


class StashTag(BaseModel):
    id: str = ""
    name: str = ""


class StashGroup(BaseModel):
    id: str = ""
    name: str = ""


class StashScene(BaseModel):
    id: str
    title: str = ""
    details: str | None = None
    date: str | None = None
    rating100: int | None = None
    studio: StashStudio | None = None
    performers: list[StashPerformer] = Field(default_factory=list)
    tags: list[StashTag] = Field(default_factory=list)
    groups: list[StashGroup] = Field(default_factory=list)
    files: list[StashFile] = Field(default_factory=list)
    screenshot_url: str | None = None
    updated_at: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SCENE_FIELDS = """
    id
    title
    details
    date
    rating100
    updated_at
    studio { id name }
    performers { id name image_path }
    tags { id name }
    groups { group { id name } }
    files { id path basename }
    paths { screenshot }
"""


def normalize_stash_url(url: str) -> str:
    """Normalize bind-all hosts (0.0.0.0, ::, [::]) to 127.0.0.1 and strip trailing '/'."""
    stripped = url.strip()
    if not stripped:
        return ""

    if "://" not in stripped:
        host_only = stripped.rstrip("/")
        if host_only in ("0.0.0.0", "::", "[::]"):
            return "127.0.0.1"
        return host_only

    parts = urlsplit(stripped)
    hostname = parts.hostname
    if hostname in ("0.0.0.0", "::"):
        auth = ""
        if parts.username is not None:
            auth = parts.username
            if parts.password is not None:
                auth += f":{parts.password}"
            auth += "@"
        port = f":{parts.port}" if parts.port is not None else ""
        netloc = f"{auth}127.0.0.1{port}"
    else:
        netloc = parts.netloc

    path = parts.path.rstrip("/")
    normalized = urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment))
    return normalized.rstrip("/")


def _parse_scene(raw: dict[str, Any]) -> StashScene:
    """Convert a raw Stash GraphQL scene dict into a StashScene model."""
    groups: list[StashGroup] = []
    for entry in raw.get("groups") or []:
        if isinstance(entry, dict) and "group" in entry and isinstance(entry["group"], dict):
            groups.append(StashGroup(**entry["group"]))
        elif isinstance(entry, dict):
            groups.append(StashGroup(**entry))

    paths = raw.get("paths") or {}
    screenshot_url = raw.get("screenshot_url")
    if screenshot_url is None and isinstance(paths, dict):
        screenshot_url = paths.get("screenshot")

    return StashScene(
        id=str(raw["id"]),
        title=raw.get("title") or "",
        details=raw.get("details"),
        date=raw.get("date"),
        rating100=raw.get("rating100"),
        studio=StashStudio(**raw["studio"]) if raw.get("studio") else None,
        performers=[StashPerformer(**p) for p in (raw.get("performers") or [])],
        tags=[StashTag(**t) for t in (raw.get("tags") or [])],
        groups=groups,
        files=[StashFile(**f) for f in (raw.get("files") or [])],
        screenshot_url=screenshot_url,
        updated_at=raw.get("updated_at"),
    )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class StashClient:
    """Async GraphQL and image client for a Stash instance."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = normalize_stash_url(base_url)
        self.api_key = api_key
        self.timeout = timeout
        self._owns_client = client is None
        self._client = client if client is not None else httpx.AsyncClient(timeout=timeout)

    def _headers(self) -> dict[str, str]:
        return {"ApiKey": self.api_key} if self.api_key else {}

    async def close(self) -> None:
        """Close the underlying httpx.AsyncClient if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    async def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GraphQL query against Stash and return the ``data`` dict."""
        url = f"{self.base_url}/graphql"
        payload: dict[str, Any] = {"query": query}
        if variables is not None:
            payload["variables"] = variables

        try:
            resp = await self._client.post(
                url,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
            )
        except (httpx.RequestError, httpx.TimeoutException) as exc:
            raise StashConnectionError(f"Failed to connect to Stash at {url}: {exc}") from exc

        if resp.status_code >= 500:
            raise StashConnectionError(f"Stash server error: HTTP {resp.status_code}")
        if resp.status_code < 200 or resp.status_code >= 300:
            raise StashQueryError(f"Stash HTTP error: {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise StashQueryError(f"Invalid JSON response from Stash: {exc}") from exc

        if not isinstance(body, dict):
            raise StashQueryError("Unexpected non-object JSON response from Stash")

        errors = body.get("errors")
        if errors:
            messages = "; ".join(
                str(err.get("message", err)) if isinstance(err, dict) else str(err)
                for err in errors
            )
            raise StashQueryError(f"Stash GraphQL error: {messages}")

        data = body.get("data")
        if data is None:
            raise StashQueryError("Stash GraphQL response missing 'data'")

        return data

    async def ping(self) -> bool:
        """Return True if Stash responds to a lightweight systemStatus query, False otherwise."""
        try:
            data = await self._graphql("query { systemStatus { status } }")
            return data.get("systemStatus") is not None
        except StashClientError:
            return False

    async def find_scene_by_id(self, scene_id: str) -> StashScene:
        """Fetch a single scene by ID, raising StashSceneNotFound if absent."""
        query = f"""
        query FindScene($id: ID!) {{
          findScene(id: $id) {{
            {_SCENE_FIELDS}
          }}
        }}
        """
        data = await self._graphql(query, {"id": scene_id})
        raw = data.get("findScene")
        if raw is None:
            raise StashSceneNotFound(f"Stash scene not found: {scene_id}")
        return _parse_scene(raw)

    async def find_scenes_by_path(self, path: str, limit: int = 10) -> list[StashScene]:
        """Find scenes whose file path exactly equals ``path``."""
        query = f"""
        query FindScenesByPath($filter: FindFilterType, $scene_filter: SceneFilterType) {{
          findScenes(filter: $filter, scene_filter: $scene_filter) {{
            scenes {{
              {_SCENE_FIELDS}
            }}
          }}
        }}
        """
        variables = {
            "filter": {"per_page": limit},
            "scene_filter": {"path": {"value": path, "modifier": "EQUALS"}},
        }
        data = await self._graphql(query, variables)
        scenes = (data.get("findScenes") or {}).get("scenes") or []
        return [_parse_scene(s) for s in scenes]

    async def find_scenes_by_filename(self, filename: str, limit: int = 10) -> list[StashScene]:
        """Find scenes whose file path includes ``filename``."""
        query = f"""
        query FindScenesByFilename($filter: FindFilterType, $scene_filter: SceneFilterType) {{
          findScenes(filter: $filter, scene_filter: $scene_filter) {{
            scenes {{
              {_SCENE_FIELDS}
            }}
          }}
        }}
        """
        variables = {
            "filter": {"per_page": limit},
            "scene_filter": {"path": {"value": filename, "modifier": "INCLUDES"}},
        }
        data = await self._graphql(query, variables)
        scenes = (data.get("findScenes") or {}).get("scenes") or []
        return [_parse_scene(s) for s in scenes]

    async def search_scenes(
        self,
        title: str,
        year: int | None = None,
        limit: int = 10,
    ) -> list[StashScene]:
        """Search scenes by title query and optional release year."""
        query = f"""
        query SearchScenes($filter: FindFilterType, $scene_filter: SceneFilterType) {{
          findScenes(filter: $filter, scene_filter: $scene_filter) {{
            scenes {{
              {_SCENE_FIELDS}
            }}
          }}
        }}
        """
        variables: dict[str, Any] = {
            "filter": {"q": title, "per_page": limit},
        }
        if year is not None:
            variables["scene_filter"] = {
                "date": {
                    "value": f"{year}-01-01",
                    "value2": f"{year}-12-31",
                    "modifier": "BETWEEN",
                }
            }
        data = await self._graphql(query, variables)
        scenes = (data.get("findScenes") or {}).get("scenes") or []
        return [_parse_scene(s) for s in scenes]

    async def fetch_image(
        self,
        path_or_url: str,
        max_bytes: int = 15 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        """Fetch an image from Stash by relative path or full URL, enforcing ``max_bytes``."""
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url
        else:
            url = f"{self.base_url}/{path_or_url.lstrip('/')}"

        try:
            async with self._client.stream(
                "GET",
                url,
                headers=self._headers(),
                timeout=self.timeout,
            ) as resp:
                if resp.status_code == 404:
                    raise StashSceneNotFound(f"Image not found: {url}")
                if resp.status_code >= 500:
                    raise StashConnectionError(f"Stash server error: HTTP {resp.status_code}")
                if resp.status_code < 200 or resp.status_code >= 300:
                    raise StashQueryError(f"Failed to fetch image: HTTP {resp.status_code}")

                content_length = resp.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > max_bytes:
                            raise StashQueryError(
                                f"Image size {content_length} exceeds max_bytes ({max_bytes})"
                            )
                    except ValueError:
                        pass

                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise StashQueryError(
                            f"Image size exceeds max_bytes ({max_bytes})"
                        )
                    chunks.append(chunk)

                raw_ct = resp.headers.get("content-type", "application/octet-stream")
                content_type = raw_ct.split(";")[0].strip() or "application/octet-stream"
                return b"".join(chunks), content_type
        except (httpx.RequestError, httpx.TimeoutException) as exc:
            raise StashConnectionError(f"Failed to fetch image from {url}: {exc}") from exc
