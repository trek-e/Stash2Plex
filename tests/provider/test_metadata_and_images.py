"""Tests for provider.mapper, provider.routes.metadata, and provider.routes.images."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from provider.mapper import scene_to_images, scene_to_metadata_item
from provider.models import AGENT_ID, build_guid
from provider.routes import images as images_route
from provider.routes import metadata as metadata_route
from shared_lib.stash_client import (
    StashConnectionError,
    StashFile,
    StashGroup,
    StashPerformer,
    StashQueryError,
    StashScene,
    StashSceneNotFound,
    StashStudio,
    StashTag,
)


def _make_scene(**overrides) -> StashScene:
    defaults = dict(
        id="42",
        title="Midnight Run",
        details="A thrilling scene.",
        date="2024-05-12",
        rating100=85,
        studio=StashStudio(id="7", name="Studio Alpha"),
        performers=[
            StashPerformer(id="10", name="Alice", image_path="/performer/10/image"),
            StashPerformer(id="11", name="Bob", image_path=None),
            StashPerformer(id="12", name=""),  # empty name should be skipped
        ],
        tags=[
            StashTag(id="1", name="Action"),
            StashTag(id="2", name=""),  # empty name should be skipped
        ],
        groups=[
            StashGroup(id="100", name="Series One"),
            StashGroup(id="101", name="Series Two"),
        ],
        files=[StashFile(id="5", path="/media/videos/midnight_run.mp4", basename="midnight_run.mp4")],
        screenshot_url="http://stash:9999/scene/42/screenshot",
    )
    defaults.update(overrides)
    return StashScene(**defaults)


def _build_test_app(
    stash_client=None,
    cache=None,
    semaphore=None,
    settings=None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(metadata_route.router)
    app.include_router(images_route.router)
    app.state.stash_client = stash_client
    app.state.cache = cache
    app.state.semaphore = semaphore or asyncio.Semaphore(4)
    app.state.settings = settings
    return app


# ---------------------------------------------------------------------------
# Mapper unit tests
# ---------------------------------------------------------------------------


def test_mapper_full_scene_studio_collection() -> None:
    scene = _make_scene()
    item = scene_to_metadata_item(scene, base_url="http://provider:9090/", collection_source="studio")

    assert item.ratingKey == "42"
    assert item.key == "/library/metadata/42"
    assert item.guid == build_guid("42")
    assert item.type == "movie"
    assert item.title == "Midnight Run"
    assert item.originallyAvailableAt == "2024-05-12"
    assert item.year == 2024
    assert item.summary == "A thrilling scene."
    assert item.studio == "Studio Alpha"

    assert len(item.Role or []) == 2
    assert item.Role[0].tag == "Alice"
    assert item.Role[0].role == ""
    assert item.Role[0].order == 0  # type: ignore[attr-defined]
    assert item.Role[0].image == "http://provider:9090/proxy/images/performer/10"  # type: ignore[attr-defined]
    assert item.Role[1].tag == "Bob"
    assert item.Role[1].order == 1  # type: ignore[attr-defined]
    assert item.Role[1].image is None  # type: ignore[attr-defined]

    assert [g.tag for g in (item.Genre or [])] == ["Action"]
    assert [c.tag for c in (item.Collection or [])] == ["Studio Alpha"]

    assert len(item.Rating or []) == 1
    assert item.Rating[0].image == "imdb://image.rating"
    assert item.Rating[0].type == "audience"
    assert item.Rating[0].value == 8.5

    assert item.thumb == "http://provider:9090/proxy/images/scene/42"
    assert item.art == "http://provider:9090/proxy/images/scene/42"
    assert len(item.Image or []) == 2
    assert item.Guid and item.Guid[0].id == build_guid("42")


def test_mapper_collection_sources_groups_and_none() -> None:
    scene = _make_scene()

    item_groups = scene_to_metadata_item(scene, base_url="http://p:9090", collection_source="groups")
    assert [c.tag for c in (item_groups.Collection or [])] == ["Series One", "Series Two"]

    item_none = scene_to_metadata_item(scene, base_url="http://p:9090", collection_source="none")
    assert item_none.Collection == []

    no_studio_scene = _make_scene(studio=None)
    item_no_studio = scene_to_metadata_item(
        no_studio_scene, base_url="http://p:9090", collection_source="studio"
    )
    assert item_no_studio.Collection == []
    assert item_no_studio.studio is None


def test_mapper_fallback_titles_and_optional_fields() -> None:
    scene_file = _make_scene(
        id="99",
        title="",
        files=[StashFile(id="1", path=r"C:\Videos\fallback_name.mkv")],
        date=None,
        rating100=None,
        screenshot_url=None,
    )
    item_file = scene_to_metadata_item(scene_file, base_url="http://p:9090")
    assert item_file.title == "fallback_name.mkv"
    assert item_file.originallyAvailableAt is None
    assert item_file.year is None
    assert item_file.Rating == []
    assert item_file.thumb is None
    assert item_file.art is None
    assert item_file.Image == []

    scene_id_only = _make_scene(id="101", title="", files=[], date="invalid-date")
    item_id = scene_to_metadata_item(scene_id_only, base_url="http://p:9090")
    assert item_id.title == "Scene 101"
    assert item_id.originallyAvailableAt is None
    assert item_id.year is None


def test_scene_to_images() -> None:
    scene = _make_scene()
    imgs = scene_to_images(scene, "http://provider:9090/")
    assert len(imgs) == 2
    assert imgs[0].type == "coverPoster"
    assert imgs[0].url == "http://provider:9090/proxy/images/scene/42"
    assert imgs[0].alt == "Midnight Run"
    assert imgs[1].type == "background"
    assert imgs[1].url == "http://provider:9090/proxy/images/scene/42"

    assert scene_to_images(_make_scene(screenshot_url=None), "http://provider:9090") == []


# ---------------------------------------------------------------------------
# GET /library/metadata/{rating_key}
# ---------------------------------------------------------------------------


def test_get_metadata_success_and_cache_population() -> None:
    scene = _make_scene()
    stash_client = MagicMock()
    stash_client.find_scene_by_id = AsyncMock(return_value=scene)
    cache = MagicMock()
    cache.get.return_value = None
    settings = SimpleNamespace(
        public_url="https://plex-provider.example.com",
        collection_source="groups",
        cache_ttl_seconds=120,
    )

    app = _build_test_app(stash_client=stash_client, cache=cache, settings=settings)
    client = TestClient(app)

    resp = client.get("/library/metadata/42")
    assert resp.status_code == 200
    body = resp.json()["MediaContainer"]
    assert body["size"] == 1
    assert body["offset"] == 0
    assert body["totalSize"] == 1
    assert body["identifier"] == AGENT_ID
    meta = body["Metadata"][0]
    assert meta["ratingKey"] == "42"
    assert meta["title"] == "Midnight Run"
    assert meta["thumb"] == "https://plex-provider.example.com/proxy/images/scene/42"
    assert meta["Collection"] == [{"tag": "Series One"}, {"tag": "Series Two"}]

    stash_client.find_scene_by_id.assert_awaited_once_with("42")
    cache.get.assert_called_once_with("meta:42")
    cache.set.assert_called_once()
    assert cache.set.call_args.args[0] == "meta:42"
    assert cache.set.call_args.kwargs["expire"] == 120


def test_get_metadata_cache_hit_skips_stash() -> None:
    scene = _make_scene()
    stash_client = MagicMock()
    stash_client.find_scene_by_id = AsyncMock()
    cache = MagicMock()
    cache.get.return_value = scene.model_dump()

    app = _build_test_app(stash_client=stash_client, cache=cache)
    client = TestClient(app)

    resp = client.get("/library/metadata/42")
    assert resp.status_code == 200
    assert resp.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "42"
    stash_client.find_scene_by_id.assert_not_called()


@pytest.mark.parametrize("bad_id", ["bad!id", "42.json", "a$b", "space%20id"])
def test_get_metadata_invalid_id_returns_400(bad_id: str) -> None:
    app = _build_test_app(stash_client=MagicMock())
    client = TestClient(app)

    resp = client.get(f"/library/metadata/{bad_id}")
    assert resp.status_code == 400


def test_get_metadata_not_found_returns_404() -> None:
    stash_client = MagicMock()
    stash_client.find_scene_by_id = AsyncMock(side_effect=StashSceneNotFound("missing"))
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    resp = client.get("/library/metadata/999")
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "exc",
    [StashConnectionError("timeout"), StashQueryError("bad graphql")],
)
def test_get_metadata_upstream_error_returns_502(exc: Exception) -> None:
    stash_client = MagicMock()
    stash_client.find_scene_by_id = AsyncMock(side_effect=exc)
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    resp = client.get("/library/metadata/42")
    assert resp.status_code == 502


# ---------------------------------------------------------------------------
# GET /library/metadata/{rating_key}/images
# ---------------------------------------------------------------------------


def test_get_metadata_images_success_and_empty() -> None:
    scene = _make_scene()
    stash_client = MagicMock()
    stash_client.find_scene_by_id = AsyncMock(return_value=scene)
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    resp = client.get("/library/metadata/42/images")
    assert resp.status_code == 200
    mc = resp.json()["MediaContainer"]
    assert mc["size"] == 2
    assert mc["offset"] == 0
    assert mc["totalSize"] == 2
    assert len(mc["Image"]) == 2
    assert mc["Image"][0]["type"] == "coverPoster"
    assert mc["Image"][1]["type"] == "background"

    # Empty screenshot_url -> 0 images
    stash_client.find_scene_by_id = AsyncMock(return_value=_make_scene(screenshot_url=None))
    resp_empty = client.get("/library/metadata/42/images")
    assert resp_empty.status_code == 200
    mc_empty = resp_empty.json()["MediaContainer"]
    assert mc_empty["size"] == 0
    assert mc_empty["totalSize"] == 0
    assert mc_empty["Image"] == []


def test_get_metadata_images_errors() -> None:
    stash_client = MagicMock()
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    assert client.get("/library/metadata/bad!id/images").status_code == 400

    stash_client.find_scene_by_id = AsyncMock(side_effect=StashSceneNotFound("missing"))
    assert client.get("/library/metadata/42/images").status_code == 404

    stash_client.find_scene_by_id = AsyncMock(side_effect=StashConnectionError("down"))
    assert client.get("/library/metadata/42/images").status_code == 502


# ---------------------------------------------------------------------------
# GET /proxy/images/scene/{scene_id} & /proxy/images/performer/{performer_id}
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("route_path", "expected_stash_path"),
    [
        ("/proxy/images/scene/42", "/scene/42/screenshot"),
        ("/proxy/images/performer/10", "/performer/10/image"),
    ],
)
def test_proxy_image_success(route_path: str, expected_stash_path: str) -> None:
    stash_client = MagicMock()
    stash_client.fetch_image = AsyncMock(return_value=(b"\x89PNG\r\n", "image/png"))
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    resp = client.get(route_path)
    assert resp.status_code == 200
    assert resp.content == b"\x89PNG\r\n"
    assert resp.headers["content-type"].startswith("image/png")
    assert resp.headers["cache-control"] == "public, max-age=3600"
    stash_client.fetch_image.assert_awaited_once_with(expected_stash_path)


@pytest.mark.parametrize(
    "route_path",
    [
        "/proxy/images/scene/bad!id",
        "/proxy/images/performer/bad!id",
    ],
)
def test_proxy_image_invalid_id_returns_400(route_path: str) -> None:
    app = _build_test_app(stash_client=MagicMock())
    client = TestClient(app)

    assert client.get(route_path).status_code == 400


@pytest.mark.parametrize(
    "route_path",
    [
        "/proxy/images/scene/42",
        "/proxy/images/performer/10",
    ],
)
def test_proxy_image_not_found_and_upstream_errors(route_path: str) -> None:
    stash_client = MagicMock()
    app = _build_test_app(stash_client=stash_client)
    client = TestClient(app)

    stash_client.fetch_image = AsyncMock(side_effect=StashSceneNotFound("not found"))
    assert client.get(route_path).status_code == 404

    stash_client.fetch_image = AsyncMock(side_effect=StashConnectionError("unreachable"))
    assert client.get(route_path).status_code == 502

    stash_client.fetch_image = AsyncMock(side_effect=StashQueryError("too large"))
    assert client.get(route_path).status_code == 502
