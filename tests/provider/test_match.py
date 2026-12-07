"""Tests for POST /library/metadata/matches (4-stage match endpoint)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import diskcache
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from provider.gaps import GapTracker
from provider.models import AGENT_ID, build_guid
from provider.routes.match import router
from shared_lib.path_mapper import PathMapper, PathRule
from shared_lib.stash_client import (
    StashConnectionError,
    StashQueryError,
    StashScene,
    StashSceneNotFound,
)


def _make_scene(
    scene_id: str = "42",
    title: str = "Sample Scene",
    date: str | None = "2024-05-12",
    screenshot_url: str | None = "/scene/42/screenshot",
) -> StashScene:
    return StashScene(
        id=scene_id,
        title=title,
        date=date,
        screenshot_url=screenshot_url,
    )


def _make_app(
    *,
    stash_client: AsyncMock | None = None,
    path_mapper: PathMapper | None = None,
    public_url: str = "http://provider.local:9090",
    plex_library_roots: list[str] | None = None,
    cache_ttl_seconds: int = 300,
    semaphore: asyncio.Semaphore | None = None,
    cache: object | None = None,
    gap_tracker: GapTracker | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    if stash_client is None:
        stash_client = AsyncMock()
        stash_client.find_scene_by_id.side_effect = StashSceneNotFound("not found")
        stash_client.find_scenes_by_path.return_value = []
        stash_client.find_scenes_by_filename.return_value = []
        stash_client.search_scenes.return_value = []

    app.state.stash_client = stash_client
    app.state.path_mapper = path_mapper
    app.state.settings = SimpleNamespace(
        public_url=public_url,
        plex_library_roots=plex_library_roots or [],
        cache_ttl_seconds=cache_ttl_seconds,
    )
    app.state.semaphore = semaphore
    app.state.cache = cache
    app.state.gap_tracker = gap_tracker if gap_tracker is not None else GapTracker()
    return app


class TestStage1Guid:
    def test_guid_match_returns_score_100_and_short_circuits(self) -> None:
        stash = AsyncMock()
        stash.find_scene_by_id.return_value = _make_scene(
            scene_id="42",
            title="Direct GUID Scene",
            date="2023-11-01",
            screenshot_url="/scene/42/screenshot",
        )
        app = _make_app(stash_client=stash, public_url="https://stash2plex.example.com/")
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={
                "guid": build_guid("42"),
                "filename": "ignored.mp4",
                "title": "Ignored Title",
            },
        )

        assert resp.status_code == 200
        mc = resp.json()["MediaContainer"]
        assert mc["size"] == 1
        assert mc["offset"] == 0
        assert mc["totalSize"] == 1
        assert mc["identifier"] == AGENT_ID
        item = mc["Metadata"][0]
        assert item["ratingKey"] == "42"
        assert item["key"] == "/library/metadata/42"
        assert item["guid"] == "tv.plex.agents.custom.stash2plex://movie/42"
        assert item["type"] == "movie"
        assert item["title"] == "Direct GUID Scene"
        assert item["year"] == 2023
        assert item["originallyAvailableAt"] == "2023-11-01"
        assert item["thumb"] == "https://stash2plex.example.com/proxy/images/scene/42"
        assert item["score"] == 100

        stash.find_scene_by_id.assert_awaited_once_with("42")
        stash.find_scenes_by_path.assert_not_awaited()
        stash.find_scenes_by_filename.assert_not_awaited()
        stash.search_scenes.assert_not_awaited()

    def test_base_url_fallback_when_public_url_empty(self) -> None:
        stash = AsyncMock()
        stash.find_scene_by_id.return_value = _make_scene(
            scene_id="7",
            screenshot_url="/scene/7/screenshot",
        )
        app = _make_app(stash_client=stash, public_url="")
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"guid": build_guid("7")},
        )

        assert resp.status_code == 200
        item = resp.json()["MediaContainer"]["Metadata"][0]
        assert item["thumb"] == "http://testserver/proxy/images/scene/7"

    def test_omits_thumb_when_no_screenshot_url(self) -> None:
        stash = AsyncMock()
        stash.find_scene_by_id.return_value = _make_scene(
            scene_id="8",
            date=None,
            screenshot_url=None,
        )
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"guid": build_guid("8")},
        )

        assert resp.status_code == 200
        item = resp.json()["MediaContainer"]["Metadata"][0]
        assert "thumb" not in item
        assert "year" not in item
        assert "originallyAvailableAt" not in item

    def test_guid_not_found_falls_through_to_stage3(self) -> None:
        stash = AsyncMock()
        stash.find_scene_by_id.side_effect = StashSceneNotFound("missing")
        stash.find_scenes_by_filename.return_value = [_make_scene(scene_id="99")]
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"guid": build_guid("404"), "filename": "clip.mp4"},
        )

        assert resp.status_code == 200
        mc = resp.json()["MediaContainer"]
        assert mc["size"] == 1
        assert mc["Metadata"][0]["ratingKey"] == "99"
        assert mc["Metadata"][0]["score"] == 85

    def test_non_matching_guid_scheme_skips_stage1(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_filename.return_value = [_make_scene(scene_id="55")]
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"guid": "plex://movie/12345", "filename": "clip.mp4"},
        )

        assert resp.status_code == 200
        stash.find_scene_by_id.assert_not_awaited()
        assert resp.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "55"


class TestStage2PathMapping:
    def test_plex_library_roots_and_path_mapper_score_100(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_path.return_value = [_make_scene(scene_id="101")]
        mapper = PathMapper(
            [
                PathRule(
                    name="nas",
                    plex_pattern=r"^/plex/media/(.*)",
                    stash_pattern=r"/stash/media/\1",
                )
            ]
        )
        app = _make_app(
            stash_client=stash,
            path_mapper=mapper,
            plex_library_roots=["/plex/media"],
        )
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"filename": "Studio/Scene.mp4"},
        )

        assert resp.status_code == 200
        mc = resp.json()["MediaContainer"]
        assert mc["size"] == 1
        assert mc["Metadata"][0]["ratingKey"] == "101"
        assert mc["Metadata"][0]["score"] == 100
        stash.find_scenes_by_path.assert_awaited_once_with("/stash/media/Studio/Scene.mp4")
        stash.find_scenes_by_filename.assert_not_awaited()

    def test_rule_plex_library_root_used_when_settings_roots_empty(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_path.return_value = [_make_scene(scene_id="102")]
        mapper = PathMapper(
            [
                PathRule(
                    name="nas",
                    plex_pattern=r"^/mnt/plex/(.*)",
                    stash_pattern=r"/data/stash/\1",
                    plex_library_root="/mnt/plex",
                )
            ]
        )
        app = _make_app(
            stash_client=stash,
            path_mapper=mapper,
            plex_library_roots=[],
        )
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"filename": r"Folder\Video.mkv"},
        )

        assert resp.status_code == 200
        assert resp.json()["MediaContainer"]["Metadata"][0]["score"] == 100
        stash.find_scenes_by_path.assert_awaited_once_with("/data/stash/Folder/Video.mkv")

    def test_no_roots_configured_maps_filename_directly(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_path.return_value = [_make_scene(scene_id="103")]
        mapper = PathMapper(
            [
                PathRule(
                    name="direct",
                    plex_pattern=r"^/plex/(.*)",
                    stash_pattern=r"/stash/\1",
                )
            ]
        )
        app = _make_app(stash_client=stash, path_mapper=mapper, plex_library_roots=[])
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"filename": "/plex/video.mp4"},
        )

        assert resp.status_code == 200
        stash.find_scenes_by_path.assert_awaited_once_with("/stash/video.mp4")


class TestStage3Basename:
    def test_basename_match_score_85_and_fallback_title(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_path.return_value = []
        stash.find_scenes_by_filename.return_value = [
            _make_scene(scene_id="200", title="")
        ]
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"filename": r"C:\Media\Subdir\Fallback Name.mp4", "title": "Unused"},
        )

        assert resp.status_code == 200
        mc = resp.json()["MediaContainer"]
        assert mc["size"] == 1
        item = mc["Metadata"][0]
        assert item["ratingKey"] == "200"
        assert item["score"] == 85
        assert item["title"] == "Fallback Name.mp4"
        stash.find_scenes_by_filename.assert_awaited_once_with("Fallback Name.mp4")
        stash.search_scenes.assert_not_awaited()


class TestStage4TitleYear:
    def test_title_year_ranking_80_and_70(self) -> None:
        stash = AsyncMock()
        stash.find_scenes_by_filename.return_value = []
        stash.search_scenes.return_value = [
            _make_scene(scene_id="301", title="Partial Match", date="2024-01-01"),
            _make_scene(scene_id="302", title="My Great Scene", date="2023-06-01"),
            _make_scene(scene_id="303", title="my great scene", date="2024-08-15"),
        ]
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"title": "My Great Scene", "year": "2024"},
        )

        assert resp.status_code == 200
        stash.search_scenes.assert_awaited_once_with("My Great Scene", year=2024)
        items = resp.json()["MediaContainer"]["Metadata"]
        assert [i["ratingKey"] for i in items] == ["303", "301", "302"]
        assert [i["score"] for i in items] == [80, 70, 70]

    def test_exact_title_without_year_gets_80(self) -> None:
        stash = AsyncMock()
        stash.search_scenes.return_value = [
            _make_scene(scene_id="304", title="Exact Title", date="2020-02-02"),
        ]
        app = _make_app(stash_client=stash)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"title": "exact title"},
        )

        assert resp.status_code == 200
        stash.search_scenes.assert_awaited_once_with("exact title", year=None)
        assert resp.json()["MediaContainer"]["Metadata"][0]["score"] == 80


class TestCachingAndManual:
    def test_cache_hit_skips_stash_and_manual_uses_distinct_key(self, tmp_path) -> None:
        stash = AsyncMock()
        stash.search_scenes.return_value = [_make_scene(scene_id="401", title="Alpha")]
        cache = diskcache.Cache(str(tmp_path / "cache"))
        try:
            app = _make_app(stash_client=stash, cache=cache)
            client = TestClient(app)

            # First call (manual=0) populates cache
            r1 = client.post(
                "/library/metadata/matches",
                json={"title": "Alpha", "year": 2024, "manual": 0},
            )
            assert r1.status_code == 200
            assert stash.search_scenes.await_count == 1

            # Second identical call hits cache
            r2 = client.post(
                "/library/metadata/matches",
                json={"title": "Alpha", "year": 2024, "manual": 0},
            )
            assert r2.status_code == 200
            assert r2.json() == r1.json()
            assert stash.search_scenes.await_count == 1

            # manual=1 uses a distinct cache key and queries Stash again
            r3 = client.post(
                "/library/metadata/matches",
                json={"title": "Alpha", "year": 2024, "manual": 1},
            )
            assert r3.status_code == 200
            assert stash.search_scenes.await_count == 2
        finally:
            cache.close()


class TestErrorsGapsAndEdgeCases:
    def test_no_match_records_gap_and_returns_empty(self) -> None:
        stash = AsyncMock()
        stash.find_scene_by_id.side_effect = StashSceneNotFound("nope")
        stash.find_scenes_by_filename.return_value = []
        stash.search_scenes.return_value = []
        gaps = GapTracker()
        app = _make_app(stash_client=stash, gap_tracker=gaps, semaphore=asyncio.Semaphore(2))
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={
                "guid": build_guid("999"),
                "filename": "/plex/missing.mp4",
                "title": "Missing Scene",
            },
        )

        assert resp.status_code == 200
        mc = resp.json()["MediaContainer"]
        assert mc["size"] == 0
        assert mc["offset"] == 0
        assert mc["totalSize"] == 0
        assert mc["Metadata"] == []
        assert gaps.count() == 1
        gap = gaps.list_gaps()[0]
        assert gap.reason == "no_match"
        assert gap.title == "Missing Scene"
        assert gap.filename == "/plex/missing.mp4"
        assert gap.guid == build_guid("999")

    def test_stash_connection_error_returns_502_records_gap_and_skips_cache(self, tmp_path) -> None:
        stash = AsyncMock()
        stash.search_scenes.side_effect = StashConnectionError("timeout")
        gaps = GapTracker()
        cache = diskcache.Cache(str(tmp_path / "cache"))
        try:
            app = _make_app(stash_client=stash, gap_tracker=gaps, cache=cache)
            client = TestClient(app)

            resp = client.post(
                "/library/metadata/matches",
                json={"title": "Broken"},
            )

            assert resp.status_code == 502
            assert gaps.count() == 1
            assert gaps.list_gaps()[0].reason == "stash_connection_error"
            assert cache.get("match:None:None:Broken:None:None") is None
        finally:
            cache.close()

    def test_stash_query_error_returns_502_and_records_gap(self) -> None:
        stash = AsyncMock()
        stash.search_scenes.side_effect = StashQueryError("bad graphql")
        gaps = GapTracker()
        app = _make_app(stash_client=stash, gap_tracker=gaps)
        client = TestClient(app)

        resp = client.post(
            "/library/metadata/matches",
            json={"title": "BadQuery"},
        )

        assert resp.status_code == 502
        assert gaps.count() == 1
        assert gaps.list_gaps()[0].reason == "stash_error"

    def test_non_dict_json_defaults_to_empty_and_returns_empty_container(self) -> None:
        gaps = GapTracker()
        app = _make_app(gap_tracker=gaps)
        client = TestClient(app)

        for payload in ([1, 2, 3], "just a string"):
            resp = client.post("/library/metadata/matches", json=payload)
            assert resp.status_code == 200
            mc = resp.json()["MediaContainer"]
            assert mc["size"] == 0
            assert mc["Metadata"] == []

        assert gaps.count() == 2
