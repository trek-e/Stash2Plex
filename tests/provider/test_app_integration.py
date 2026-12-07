"""End-to-end integration tests for the Stash2Plex v2 FastAPI application."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import diskcache
import httpx
import pytest
from fastapi.testclient import TestClient

from provider import __version__
from provider.config import ProviderSettings, get_settings
from provider.gaps import GapTracker
from provider.main import app, lifespan
from provider.models import AGENT_ID, AGENT_SCHEME, build_guid
from shared_lib.path_mapper import PathMapper, PathRule
from shared_lib.stash_client import StashClient

_SAMPLE_SCENE_RAW: dict[str, Any] = {
    "id": "42",
    "title": "Midnight Run",
    "details": "A classic test scene.",
    "date": "2024-05-15",
    "rating100": 85,
    "updated_at": "2024-05-16T00:00:00Z",
    "studio": {"id": "7", "name": "Studio One"},
    "performers": [
        {"id": "101", "name": "Alice", "image_path": "/performer/101/image"},
        {"id": "102", "name": "Bob", "image_path": None},
    ],
    "tags": [{"id": "201", "name": "Action"}],
    "groups": [{"group": {"id": "301", "name": "Series A"}}],
    "files": [
        {
            "id": "501",
            "path": "/stash/media/Studio One/Midnight Run.mp4",
            "basename": "Midnight Run.mp4",
        }
    ],
    "paths": {"screenshot": "http://stash.local:9999/scene/42/screenshot"},
}

_FAKE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF"


def _make_mock_transport() -> httpx.MockTransport:
    """Create an httpx.MockTransport simulating Stash GraphQL and image endpoints."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("ApiKey") == "test-stash-key"

        if request.url.path == "/graphql":
            body = json.loads(request.content.decode("utf-8"))
            query: str = body.get("query", "")
            variables: dict[str, Any] = body.get("variables") or {}

            if "systemStatus" in query:
                return httpx.Response(200, json={"data": {"systemStatus": {"status": "OK"}}})

            if "FindScene(" in query:
                scene_id = variables.get("id")
                if scene_id == "42":
                    return httpx.Response(200, json={"data": {"findScene": _SAMPLE_SCENE_RAW}})
                return httpx.Response(200, json={"data": {"findScene": None}})

            if "FindScenesByPath" in query:
                path_val = variables.get("scene_filter", {}).get("path", {}).get("value")
                if path_val == "/stash/media/Studio One/Midnight Run.mp4":
                    return httpx.Response(
                        200, json={"data": {"findScenes": {"scenes": [_SAMPLE_SCENE_RAW]}}}
                    )
                return httpx.Response(200, json={"data": {"findScenes": {"scenes": []}}})

            if "FindScenesByFilename" in query:
                fname = variables.get("scene_filter", {}).get("path", {}).get("value")
                if fname == "Midnight Run.mp4":
                    return httpx.Response(
                        200, json={"data": {"findScenes": {"scenes": [_SAMPLE_SCENE_RAW]}}}
                    )
                return httpx.Response(200, json={"data": {"findScenes": {"scenes": []}}})

            if "SearchScenes" in query:
                q_str = variables.get("filter", {}).get("q", "")
                if "midnight" in q_str.lower():
                    return httpx.Response(
                        200, json={"data": {"findScenes": {"scenes": [_SAMPLE_SCENE_RAW]}}}
                    )
                return httpx.Response(200, json={"data": {"findScenes": {"scenes": []}}})

            return httpx.Response(200, json={"data": {}})

        if request.url.path == "/scene/42/screenshot":
            return httpx.Response(
                200,
                content=_FAKE_PNG,
                headers={"Content-Type": "image/png"},
            )

        if request.url.path == "/performer/101/image":
            return httpx.Response(
                200,
                content=_FAKE_JPEG,
                headers={"Content-Type": "image/jpeg"},
            )

        return httpx.Response(404, content=b"Not Found")

    return httpx.MockTransport(handler)


@pytest.fixture
def configured_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Configure app.state with a MockTransport-backed StashClient and temp cache."""
    get_settings.cache_clear()
    monkeypatch.setenv("S2P_STASH_URL", "http://stash.local:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "test-stash-key")
    monkeypatch.setenv("S2P_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("S2P_API_KEY", "")

    settings = ProviderSettings(
        stash_url="http://stash.local:9999",
        stash_api_key="test-stash-key",
        collection_source="studio",
        plex_library_roots=["/plex/media"],
        path_rules=[
            {
                "name": "media",
                "plex_pattern": r"^/plex/media/(.*)",
                "stash_pattern": r"/stash/media/\1",
            }
        ],
        cache_dir=str(tmp_path / "cache"),
        api_key="",
    )

    transport = _make_mock_transport()
    http_client = httpx.AsyncClient(transport=transport)
    stash_client = StashClient(
        settings.stash_url,
        settings.stash_api_key,
        client=http_client,
    )
    path_mapper = PathMapper([PathRule(**r) for r in settings.path_rules])
    cache = diskcache.Cache(str(tmp_path / "cache"))

    app.state.settings = settings
    app.state.stash_client = stash_client
    app.state.path_mapper = path_mapper
    app.state.cache = cache
    app.state.semaphore = asyncio.Semaphore(8)
    app.state.gap_tracker = GapTracker(500)
    app.state.stash_reachable = True

    yield app

    cache.close()
    asyncio.run(http_client.aclose())
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Lifespan tests
# ---------------------------------------------------------------------------


def test_lifespan_initializes_state_and_handles_cache_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("S2P_STASH_URL", "http://127.0.0.1:59999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "test-key")
    monkeypatch.setenv("S2P_CACHE_DIR", str(tmp_path / "unused"))
    monkeypatch.setenv("S2P_API_KEY", "")

    # Force diskcache.Cache to raise so we exercise the fallback-to-None branch
    def _broken_cache(*args: Any, **kwargs: Any) -> Any:
        raise OSError("read-only filesystem")

    monkeypatch.setattr("provider.main.diskcache.Cache", _broken_cache)

    async def _run() -> None:
        async with lifespan(app):
            assert app.state.settings.stash_url == "http://127.0.0.1:59999"
            assert isinstance(app.state.stash_client, StashClient)
            assert isinstance(app.state.path_mapper, PathMapper)
            assert app.state.cache is None
            assert isinstance(app.state.semaphore, asyncio.Semaphore)
            assert isinstance(app.state.gap_tracker, GapTracker)
            assert app.state.stash_reachable is False
            assert isinstance(app.state.start_time, float)

    asyncio.run(_run())
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Endpoint integration tests
# ---------------------------------------------------------------------------


def test_manifest_and_health(configured_app) -> None:
    client = TestClient(configured_app, raise_server_exceptions=True)

    manifest_resp = client.get("/")
    assert manifest_resp.status_code == 200
    mp = manifest_resp.json()["MediaProvider"]
    assert mp["identifier"] == AGENT_ID
    assert mp["title"] == "Stash2Plex"
    assert mp["version"] == __version__
    assert mp["Types"][0]["Scheme"][0]["scheme"] == AGENT_SCHEME
    feature_types = {f["type"] for f in mp["Feature"]}
    assert feature_types == {"match", "metadata", "images"}

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    h = health_resp.json()
    assert h["status"] == "healthy"
    assert h["stash_reachable"] is True
    assert h["mode"] == "pull-only"
    assert h["collection_source"] == "studio"
    assert h["gaps_recorded"] == 0


def test_match_stages_and_gaps_flow(configured_app) -> None:
    client = TestClient(configured_app, raise_server_exceptions=True)

    # 1. Match by GUID
    r1 = client.post(
        "/library/metadata/matches",
        json={"guid": build_guid("42"), "title": "Ignored"},
    )
    assert r1.status_code == 200
    mc1 = r1.json()["MediaContainer"]
    assert mc1["size"] == 1
    assert mc1["Metadata"][0]["ratingKey"] == "42"
    assert mc1["Metadata"][0]["score"] == 100

    # 2. Match by filename + plex_library_roots + PathMapper
    r2 = client.post(
        "/library/metadata/matches",
        json={"filename": "Studio One/Midnight Run.mp4"},
    )
    assert r2.status_code == 200
    assert r2.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "42"

    # 3. Match by title fallback
    r3 = client.post(
        "/library/metadata/matches",
        json={"title": "Midnight Run", "year": 2024},
    )
    assert r3.status_code == 200
    assert r3.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "42"

    # 4. Unmatched records a gap
    r4 = client.post(
        "/library/metadata/matches",
        json={"title": "Nonexistent Scene", "filename": "missing.mp4"},
    )
    assert r4.status_code == 200
    assert r4.json()["MediaContainer"]["size"] == 0

    gaps_resp = client.get("/gaps")
    assert gaps_resp.status_code == 200
    gaps_body = gaps_resp.json()
    assert gaps_body["count"] == 1
    assert gaps_body["gaps"][0]["title"] == "Nonexistent Scene"

    del_resp = client.delete("/gaps")
    assert del_resp.status_code == 200
    assert del_resp.json()["cleared"] == 1
    assert client.get("/gaps").json()["count"] == 0


def test_metadata_and_images_and_proxy(configured_app) -> None:
    client = TestClient(configured_app, raise_server_exceptions=True)

    # Metadata found
    meta_resp = client.get("/library/metadata/42")
    assert meta_resp.status_code == 200
    item = meta_resp.json()["MediaContainer"]["Metadata"][0]
    assert item["ratingKey"] == "42"
    assert item["title"] == "Midnight Run"
    assert item["year"] == 2024
    assert item["studio"] == "Studio One"
    assert item["Collection"] == [{"tag": "Studio One"}]
    assert item["Genre"] == [{"tag": "Action"}]
    assert len(item["Role"]) == 2
    assert item["Rating"][0]["value"] == 8.5

    # Metadata not found
    assert client.get("/library/metadata/999").status_code == 404

    # Metadata invalid ratingKey
    assert client.get("/library/metadata/bad!key").status_code == 400

    # Images endpoint
    imgs_resp = client.get("/library/metadata/42/images")
    assert imgs_resp.status_code == 200
    imgs = imgs_resp.json()["MediaContainer"]["Image"]
    assert {img["type"] for img in imgs} == {"coverPoster", "background"}

    # Proxy scene screenshot
    scene_img = client.get("/proxy/images/scene/42")
    assert scene_img.status_code == 200
    assert scene_img.content == _FAKE_PNG
    assert scene_img.headers["content-type"] == "image/png"
    assert scene_img.headers["cache-control"] == "public, max-age=3600"

    # Proxy performer image
    perf_img = client.get("/proxy/images/performer/101")
    assert perf_img.status_code == 200
    assert perf_img.content == _FAKE_JPEG
    assert perf_img.headers["content-type"] == "image/jpeg"

    # Proxy 404
    assert client.get("/proxy/images/scene/999").status_code == 404


def test_api_key_authentication(configured_app) -> None:
    configured_app.state.settings = configured_app.state.settings.model_copy(
        update={"api_key": "super-secret-token"}
    )
    client = TestClient(configured_app, raise_server_exceptions=True)

    # /health is exempt from API key auth
    assert client.get("/health").status_code == 200

    # Missing or wrong key -> 401
    assert client.get("/").status_code == 401
    assert client.get("/", headers={"x-api-key": "wrong"}).status_code == 401
    assert client.get("/gaps", headers={"authorization": "Bearer wrong"}).status_code == 401

    # Valid x-api-key -> 200
    assert client.get("/", headers={"x-api-key": "super-secret-token"}).status_code == 200

    # Valid Authorization: Bearer -> 200
    assert (
        client.get("/gaps", headers={"authorization": "Bearer super-secret-token"}).status_code
        == 200
    )
