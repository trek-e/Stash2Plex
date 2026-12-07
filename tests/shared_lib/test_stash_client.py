"""
Tests for shared_lib.stash_client — Async Stash GraphQL & image client.
"""
import json
import httpx
import pytest

from shared_lib import (
    StashClient,
    StashClientError,
    StashConnectionError,
    StashFile,
    StashGroup,
    StashPerformer,
    StashQueryError,
    StashScene,
    StashSceneNotFound,
    StashStudio,
    StashTag,
    normalize_stash_url,
)


def _sample_scene_payload(scene_id: str = "42") -> dict:
    return {
        "id": scene_id,
        "title": "Sample Scene",
        "details": "Scene description",
        "date": "2024-05-01",
        "rating100": 90,
        "updated_at": "2024-06-01T12:00:00Z",
        "studio": {"id": "7", "name": "Test Studio"},
        "performers": [
            {"id": "10", "name": "Performer A", "image_path": "/performer/10/image"}
        ],
        "tags": [{"id": "3", "name": "Tag1"}],
        "groups": [{"group": {"id": "9", "name": "Collection X"}}],
        "files": [{"id": "100", "path": "/media/scene.mp4", "basename": "scene.mp4"}],
        "paths": {"screenshot": "/scene/42/screenshot"},
    }


# ---------------------------------------------------------------------------
# normalize_stash_url
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://0.0.0.0:9999/", "http://127.0.0.1:9999"),
        ("http://[::]:9999/", "http://127.0.0.1:9999"),
        ("http://[::]", "http://127.0.0.1"),
        ("http://localhost:9999///", "http://localhost:9999"),
        ("https://stash.example.com/sub/", "https://stash.example.com/sub"),
        ("0.0.0.0", "127.0.0.1"),
        ("::", "127.0.0.1"),
        ("[::]", "127.0.0.1"),
    ],
)
def test_normalize_stash_url(raw: str, expected: str):
    assert normalize_stash_url(raw) == expected


# ---------------------------------------------------------------------------
# ping
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ping_success():
    seen_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(200, json={"data": {"systemStatus": {"status": "OK"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://0.0.0.0:9999/", api_key="secret-key", client=http)
        assert await client.ping() is True
        assert seen_headers.get("apikey") == "secret-key"


@pytest.mark.asyncio
async def test_ping_failure_returns_false():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        assert await client.ping() is False


# ---------------------------------------------------------------------------
# find_scene_by_id
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_find_scene_by_id_success():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("ApiKey") == "my-key"
        body = json.loads(request.content)
        assert body["variables"] == {"id": "42"}
        return httpx.Response(200, json={"data": {"findScene": _sample_scene_payload("42")}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999/", api_key="my-key", client=http)
        scene = await client.find_scene_by_id("42")

    assert isinstance(scene, StashScene)
    assert scene.id == "42"
    assert scene.title == "Sample Scene"
    assert scene.rating100 == 90
    assert scene.studio == StashStudio(id="7", name="Test Studio")
    assert scene.performers == [
        StashPerformer(id="10", name="Performer A", image_path="/performer/10/image")
    ]
    assert scene.tags == [StashTag(id="3", name="Tag1")]
    assert scene.groups == [StashGroup(id="9", name="Collection X")]
    assert scene.files == [StashFile(id="100", path="/media/scene.mp4", basename="scene.mp4")]
    assert scene.screenshot_url == "/scene/42/screenshot"
    assert scene.updated_at == "2024-06-01T12:00:00Z"


@pytest.mark.asyncio
async def test_find_scene_by_id_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"findScene": None}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashSceneNotFound):
            await client.find_scene_by_id("999")


# ---------------------------------------------------------------------------
# find_scenes_by_path / find_scenes_by_filename / search_scenes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_find_scenes_by_path():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"findScenes": {"scenes": [_sample_scene_payload("1")]}}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        scenes = await client.find_scenes_by_path("/media/scene.mp4", limit=5)

    assert len(scenes) == 1
    assert scenes[0].id == "1"
    assert captured["variables"] == {
        "filter": {"per_page": 5},
        "scene_filter": {"path": {"value": "/media/scene.mp4", "modifier": "EQUALS"}},
    }


@pytest.mark.asyncio
async def test_find_scenes_by_filename():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"findScenes": {"scenes": [_sample_scene_payload("2")]}}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        scenes = await client.find_scenes_by_filename("scene.mp4", limit=3)

    assert len(scenes) == 1
    assert captured["variables"] == {
        "filter": {"per_page": 3},
        "scene_filter": {"path": {"value": "scene.mp4", "modifier": "INCLUDES"}},
    }


@pytest.mark.asyncio
async def test_search_scenes_with_and_without_year():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"findScenes": {"scenes": [_sample_scene_payload("3")]}}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        res1 = await client.search_scenes("Sample", limit=7)
        res2 = await client.search_scenes("Sample", year=2024, limit=4)

    assert len(res1) == 1
    assert calls[0]["variables"] == {"filter": {"q": "Sample", "per_page": 7}}
    assert len(res2) == 1
    assert calls[1]["variables"] == {
        "filter": {"q": "Sample", "per_page": 4},
        "scene_filter": {
            "date": {"value": "2024-01-01", "value2": "2024-12-31", "modifier": "BETWEEN"}
        },
    }


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_graphql_errors_raise_query_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "syntax error"}], "data": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashQueryError, match="syntax error"):
            await client.find_scene_by_id("1")


@pytest.mark.asyncio
async def test_null_data_raises_query_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashQueryError):
            await client.find_scene_by_id("1")


@pytest.mark.asyncio
async def test_network_timeout_raises_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashConnectionError):
            await client.find_scene_by_id("1")


@pytest.mark.asyncio
async def test_http_5xx_raises_connection_error_and_4xx_raises_query_error():
    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway")

    def handler_401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashConnectionError):
            await client.find_scene_by_id("1")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_401)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashQueryError):
            await client.find_scene_by_id("1")


# ---------------------------------------------------------------------------
# fetch_image
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_image_relative_and_full_url():
    urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("ApiKey") == "img-key"
        urls.append(str(request.url))
        return httpx.Response(
            200,
            content=b"\x89PNG\r\n\x1a\n",
            headers={"content-type": "image/png; charset=utf-8"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://0.0.0.0:9999/", api_key="img-key", client=http)
        data1, ct1 = await client.fetch_image("/scene/1/screenshot")
        data2, ct2 = await client.fetch_image("https://cdn.example.com/thumb.png")

    assert data1 == b"\x89PNG\r\n\x1a\n"
    assert ct1 == "image/png"
    assert data2 == b"\x89PNG\r\n\x1a\n"
    assert ct2 == "image/png"
    assert urls == [
        "http://127.0.0.1:9999/scene/1/screenshot",
        "https://cdn.example.com/thumb.png",
    ]


@pytest.mark.asyncio
async def test_fetch_image_404_raises_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashSceneNotFound):
            await client.fetch_image("/scene/999/screenshot")


@pytest.mark.asyncio
async def test_fetch_image_oversize_raises_query_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"x" * 1024,
            headers={"content-type": "image/jpeg"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashQueryError, match="max_bytes"):
            await client.fetch_image("/scene/1/screenshot", max_bytes=100)


@pytest.mark.asyncio
async def test_fetch_image_network_error_raises_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = StashClient("http://localhost:9999", api_key="k", client=http)
        with pytest.raises(StashConnectionError):
            await client.fetch_image("/scene/1/screenshot")


# ---------------------------------------------------------------------------
# close lifecycle
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_close_only_closes_owned_client():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"systemStatus": {"status": "OK"}}})

    external = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = StashClient("http://localhost:9999", api_key="k", client=external)
    await client.close()
    assert not external.is_closed
    await external.aclose()

    owned = StashClient("http://localhost:9999", api_key="k")
    await owned.close()
    assert owned._client.is_closed
