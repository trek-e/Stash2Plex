"""Tests for v2 provider config, models, manifest, health, and gaps."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from provider import __version__, config
from provider.config import ProviderSettings, get_settings
from provider.gaps import GapRecord, GapTracker
from provider.models import (
    AGENT_ID,
    AGENT_SCHEME,
    MediaContainerResponse,
    MetadataItem,
    PlexGuid,
    PlexImage,
    PlexRating,
    PlexRole,
    PlexTag,
    build_guid,
    parse_guid,
)
from provider.routes import gaps as gaps_route
from provider.routes import health as health_route
from provider.routes import manifest as manifest_route


# ---------------------------------------------------------------------------
# ProviderSettings / config tests
# ---------------------------------------------------------------------------


def test_settings_defaults_and_required_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")
    monkeypatch.setattr(config, "_YAML_CONFIG_PATH", "/nonexistent/provider.yml")

    settings = ProviderSettings()
    assert settings.stash_url == "http://localhost:9999"
    assert settings.stash_api_key == "secret-key"
    assert settings.host == "127.0.0.1"
    assert settings.provider_port == 9090
    assert settings.public_url == ""
    assert settings.api_key == ""
    assert settings.log_level == "info"
    assert settings.collection_source == "studio"
    assert settings.plex_library_roots == []
    assert settings.path_rules == []
    assert settings.cache_dir == "/cache"
    assert settings.cache_ttl_seconds == 300
    assert settings.max_concurrent_stash_requests == 8
    assert settings.stash_timeout_seconds == 10.0
    assert settings.gap_history_limit == 500
    assert settings.plex_url == ""
    assert settings.plex_token == ""


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://0.0.0.0:9999/", "http://127.0.0.1:9999"),
        ("http://0.0.0.0:9999", "http://127.0.0.1:9999"),
        ("http://[::]:9999/", "http://127.0.0.1:9999"),
        ("https://[::]/", "https://127.0.0.1"),
        ("http://stash.local:9999///", "http://stash.local:9999"),
        ("http://localhost:9999/graphql/", "http://localhost:9999/graphql"),
    ],
)
def test_stash_url_normalization(
    monkeypatch: pytest.MonkeyPatch, raw_url: str, expected: str
) -> None:
    monkeypatch.setenv("S2P_STASH_URL", raw_url)
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")

    settings = ProviderSettings()
    assert settings.stash_url == expected


@pytest.mark.parametrize("source", ["studio", "groups", "none"])
def test_collection_source_valid_values(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")
    monkeypatch.setenv("S2P_COLLECTION_SOURCE", source)

    settings = ProviderSettings()
    assert settings.collection_source == source


def test_collection_source_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")
    monkeypatch.setenv("S2P_COLLECTION_SOURCE", "invalid")

    with pytest.raises(ValidationError):
        ProviderSettings()


def test_plex_library_roots_parsing_env_comma_separated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")
    monkeypatch.setenv("S2P_PLEX_LIBRARY_ROOTS", "/media/movies, /media/scenes , ")

    settings = ProviderSettings()
    assert settings.plex_library_roots == ["/media/movies", "/media/scenes"]


def test_plex_library_roots_parsing_list_and_empty() -> None:
    s1 = ProviderSettings(
        stash_url="http://localhost:9999",
        stash_api_key="k",
        plex_library_roots=["/a", " /b "],
    )
    assert s1.plex_library_roots == ["/a", "/b"]

    s2 = ProviderSettings(
        stash_url="http://localhost:9999",
        stash_api_key="k",
        plex_library_roots="",  # type: ignore[arg-type]
    )
    assert s2.plex_library_roots == []


def test_get_settings_exits_cleanly_on_missing_required(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("S2P_STASH_URL", raising=False)
    monkeypatch.delenv("S2P_STASH_API_KEY", raising=False)
    get_settings.cache_clear()

    with pytest.raises(SystemExit) as exc_info:
        get_settings()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "S2P_STASH_URL" in captured.err
    assert "S2P_STASH_API_KEY" in captured.err
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Models & GUID helper tests
# ---------------------------------------------------------------------------


def test_agent_constants() -> None:
    assert AGENT_ID == "tv.plex.agents.custom.stash2plex"
    assert AGENT_SCHEME == "tv.plex.agents.custom.stash2plex"


def test_build_guid() -> None:
    assert build_guid(123) == "tv.plex.agents.custom.stash2plex://movie/123"
    assert build_guid("456") == "tv.plex.agents.custom.stash2plex://movie/456"


@pytest.mark.parametrize(
    ("guid", "expected"),
    [
        ("tv.plex.agents.custom.stash2plex://movie/123", "123"),
        ("tv.plex.agents.custom.stash2plex://123", "123"),
        ("tv.plex.agents.custom.stash2plex://movie/abc-123/", "abc-123"),
        ("tv.plex.agents.custom.stash2plex://movie/", None),
        ("tv.plex.agents.custom.stash2plex://", None),
        ("tv.plex.agents.custom.stash2plex://show/123", None),
        ("plex://movie/123", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_guid(guid: str | None, expected: str | None) -> None:
    assert parse_guid(guid) == expected


def test_metadata_models_exclude_none_and_extra_allow() -> None:
    item = MetadataItem(
        ratingKey="42",
        key="/library/metadata/42",
        guid=build_guid(42),
        title="Example Scene",
        Genre=[PlexTag(tag="Action")],
        Role=[PlexRole(tag="Performer A", role="Lead", thumb="http://example.com/a.jpg")],
        Rating=[PlexRating(image="imdb://image.rating", value=8.5, type="audience")],
        Image=[PlexImage(type="coverPoster", url="http://example.com/poster.jpg")],
        Guid=[PlexGuid(id="stash://42")],
        customExtraField="kept",  # type: ignore[call-arg]
    )
    dumped = item.model_dump(exclude_none=True)
    assert dumped["ratingKey"] == "42"
    assert dumped["customExtraField"] == "kept"
    assert "summary" not in dumped
    assert dumped["Genre"] == [{"tag": "Action"}]

    container = MediaContainerResponse(
        size=1,
        identifier=AGENT_ID,
        Metadata=[item],
    )
    c_dump = container.model_dump(exclude_none=True)
    assert c_dump["size"] == 1
    assert c_dump["identifier"] == AGENT_ID
    assert len(c_dump["Metadata"]) == 1


# ---------------------------------------------------------------------------
# Manifest route tests
# ---------------------------------------------------------------------------


def test_manifest_endpoint() -> None:
    app = FastAPI()
    app.include_router(manifest_route.router)
    client = TestClient(app)

    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.json()["MediaProvider"]
    assert body["identifier"] == "tv.plex.agents.custom.stash2plex"
    assert body["title"] == "Stash2Plex"
    assert body["version"] == __version__
    assert body["Types"] == [
        {"type": 1, "Scheme": [{"scheme": "tv.plex.agents.custom.stash2plex"}]}
    ]
    assert body["Feature"] == [
        {"type": "match", "key": "/library/metadata/matches"},
        {"type": "metadata", "key": "/library/metadata"},
        {"type": "images", "key": "/library/metadata"},
    ]


# ---------------------------------------------------------------------------
# Health route tests
# ---------------------------------------------------------------------------


def test_health_endpoint_healthy_and_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
    monkeypatch.setenv("S2P_STASH_API_KEY", "secret-key")
    monkeypatch.setenv("S2P_COLLECTION_SOURCE", "groups")

    app = FastAPI()
    app.include_router(health_route.router)
    tracker = GapTracker(limit=10)
    tracker.record(title="Unmatched", filename="/media/x.mp4", reason="no match")
    app.state.gap_tracker = tracker
    app.state.settings = ProviderSettings()
    app.state.stash_reachable = True

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["version"] == __version__
    assert isinstance(data["uptime_seconds"], int)
    assert data["stash_reachable"] is True
    assert data["mode"] == "pull-only"
    assert data["collection_source"] == "groups"
    assert data["gaps_recorded"] == 1

    app.state.stash_reachable = False
    resp_degraded = client.get("/health")
    assert resp_degraded.status_code == 200
    assert resp_degraded.json()["status"] == "degraded"


# ---------------------------------------------------------------------------
# Gaps tracker & route tests
# ---------------------------------------------------------------------------


def test_gap_tracker_operations() -> None:
    tracker = GapTracker(limit=2)
    assert tracker.count() == 0

    g1 = tracker.record(title="First", filename="a.mp4", guid="g1", reason="missing")
    assert isinstance(g1, GapRecord)
    tracker.record(title="Second", filename="b.mp4", guid="g2", reason="missing")
    tracker.record(title="Third", filename="c.mp4", guid="g3", reason="missing")

    # maxlen=2 evicts First
    assert tracker.count() == 2
    listed = tracker.list_gaps()
    assert [g.title for g in listed] == ["Third", "Second"]
    assert [g.title for g in tracker.list_gaps(limit=1)] == ["Third"]

    cleared = tracker.clear()
    assert cleared == 2
    assert tracker.count() == 0
    assert tracker.list_gaps() == []


def test_gaps_routes() -> None:
    app = FastAPI()
    app.include_router(gaps_route.router)
    tracker = GapTracker(limit=50)
    tracker.record(title="Scene 1", filename="/movies/s1.mp4", reason="not found")
    tracker.record(title="Scene 2", filename="/movies/s2.mp4", reason="ambiguous")
    app.state.gap_tracker = tracker

    client = TestClient(app)

    resp = client.get("/gaps?limit=100")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["count"] == 2
    assert len(payload["gaps"]) == 2
    assert payload["gaps"][0]["title"] == "Scene 2"

    resp_limited = client.get("/gaps?limit=1")
    assert resp_limited.status_code == 200
    assert resp_limited.json()["count"] == 1
    assert len(resp_limited.json()["gaps"]) == 1

    del_resp = client.delete("/gaps")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"cleared": 2}

    after_del = client.get("/gaps")
    assert after_del.status_code == 200
    assert after_del.json() == {"count": 0, "gaps": []}
