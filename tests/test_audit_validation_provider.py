"""Regression tests for validation, provider, and release-drift audit fixes (H8, H9, M11-M14, L3, L4)."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from pydantic import BaseModel, ValidationError


def _install_provider_stubs_if_missing() -> None:
    """Provide minimal stubs for optional provider-only deps when absent from .venv."""
    if importlib.util.find_spec("pydantic_settings") is None:
        ps_mod = types.ModuleType("pydantic_settings")

        class SettingsConfigDict(dict):
            pass

        class PydanticBaseSettingsSource:
            pass

        class BaseSettings(BaseModel):
            model_config = SettingsConfigDict()

            def __init__(self, **values):
                prefix = str(self.model_config.get("env_prefix", ""))
                merged = {}
                for field_name in type(self).model_fields:
                    env_key = f"{prefix}{field_name}".upper()
                    if field_name not in values and env_key in os.environ:
                        merged[field_name] = os.environ[env_key]
                merged.update(values)
                super().__init__(**merged)

        ps_mod.BaseSettings = BaseSettings
        ps_mod.PydanticBaseSettingsSource = PydanticBaseSettingsSource
        ps_mod.SettingsConfigDict = SettingsConfigDict
        sys.modules.setdefault("pydantic_settings", ps_mod)

    if importlib.util.find_spec("fastapi") is None:
        fastapi_mod = types.ModuleType("fastapi")
        responses_mod = types.ModuleType("fastapi.responses")

        class JSONResponse:
            def __init__(self, content=None, status_code: int = 200):
                self.content = content
                self.status_code = status_code

            def json(self):
                return self.content

        class Response:
            def __init__(self, status_code: int = 200):
                self.status_code = status_code

        class Request:
            pass

        class APIRouter:
            def get(self, *_args, **_kwargs):
                return lambda fn: fn

            def post(self, *_args, **_kwargs):
                return lambda fn: fn

        class FastAPI:
            def __init__(self, **_kwargs):
                pass

            def include_router(self, *_args, **_kwargs):
                pass

            def middleware(self, *_args, **_kwargs):
                return lambda fn: fn

        fastapi_mod.FastAPI = FastAPI
        fastapi_mod.APIRouter = APIRouter
        fastapi_mod.Request = Request
        fastapi_mod.Response = Response
        responses_mod.JSONResponse = JSONResponse
        fastapi_mod.responses = responses_mod
        sys.modules.setdefault("fastapi", fastapi_mod)
        sys.modules.setdefault("fastapi.responses", responses_mod)

    if importlib.util.find_spec("httpx") is None:
        httpx_mod = types.ModuleType("httpx")
        httpx_mod.ConnectError = ConnectionError
        httpx_mod.TimeoutException = TimeoutError
        httpx_mod.AsyncClient = MagicMock
        sys.modules.setdefault("httpx", httpx_mod)

    if importlib.util.find_spec("pythonjsonlogger") is None:
        pjl_mod = types.ModuleType("pythonjsonlogger")
        pjl_json_mod = types.ModuleType("pythonjsonlogger.json")

        class JsonFormatter(logging.Formatter):
            def __init__(self, *_args, **_kwargs):
                super().__init__()

        pjl_json_mod.JsonFormatter = JsonFormatter
        pjl_mod.json = pjl_json_mod
        sys.modules.setdefault("pythonjsonlogger", pjl_mod)
        sys.modules.setdefault("pythonjsonlogger.json", pjl_json_mod)


_install_provider_stubs_if_missing()

from provider.config import ProviderSettings, get_settings  # noqa: E402
from provider.main import _normalize_uvicorn_log_level, log_requests, verify_api_key  # noqa: E402
from provider.routes.match import match  # noqa: E402
from validation.config import Stash2PlexConfig  # noqa: E402
from validation.limits import MAX_TAGS, PLEX_LIMITS  # noqa: E402
from validation.scene_extractor import extract_scene_metadata, get_scene_file_path  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


def _base_config(**overrides) -> Stash2PlexConfig:
    params = {
        "plex_url": "http://localhost:32400",
        "plex_token": "valid_token_12345",
        **overrides,
    }
    return Stash2PlexConfig(**params)


def _make_request(body=None, headers: dict[str, str] | None = None, path: str = "/"):
    req = MagicMock()
    req.method = "POST"
    req.url.path = path
    req.headers = {k.lower(): v for k, v in (headers or {}).items()}
    req.json = AsyncMock(return_value=body)
    return req


class TestH8ReconcileValidators:
    """H8: validate_reconcile_interval & validate_reconcile_scope handle None/blank/padded strings."""

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_reconcile_interval_none_or_blank_uses_default(self, raw):
        cfg = _base_config(reconcile_interval=raw)
        assert cfg.reconcile_interval == "never"

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_reconcile_scope_none_or_blank_uses_default(self, raw):
        cfg = _base_config(reconcile_scope=raw)
        assert cfg.reconcile_scope == "24h"

    def test_reconcile_interval_strips_and_lowercases(self):
        cfg = _base_config(reconcile_interval="  DAILY  ")
        assert cfg.reconcile_interval == "daily"

    def test_reconcile_scope_strips_and_lowercases(self):
        cfg = _base_config(reconcile_scope="  7DAYS  ")
        assert cfg.reconcile_scope == "7days"

    def test_reconcile_interval_rejects_invalid(self):
        with pytest.raises(ValidationError):
            _base_config(reconcile_interval="monthly")

    def test_reconcile_scope_rejects_invalid(self):
        with pytest.raises(ValidationError):
            _base_config(reconcile_scope="30days")


class TestH9BooleanValidatorDefaults:
    """H9: validate_booleans falls back to field default on None/blank, rejects invalid strings."""

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_boolean_none_or_blank_uses_field_default(self, raw):
        cfg = _base_config(strict_matching=raw, preserve_plex_edits=raw)
        assert cfg.strict_matching is True
        assert cfg.preserve_plex_edits is False

    def test_boolean_padded_string_accepted(self):
        cfg = _base_config(strict_matching=" false ", preserve_plex_edits=" YES ")
        assert cfg.strict_matching is False
        assert cfg.preserve_plex_edits is True

    @pytest.mark.parametrize("bad", ["maybe", "2", "y"])
    def test_boolean_invalid_nonempty_string_rejected(self, bad):
        with pytest.raises(ValidationError):
            _base_config(strict_matching=bad)


class TestM11MatchBodyAndMiddlewareLogging:
    """M11: non-dict JSON body in match & try/finally in log_requests."""

    @pytest.mark.parametrize("payload", [[1, 2, 3], "a string", 42, None])
    def test_match_handles_non_dict_json_body(self, payload):
        req = _make_request(body=payload, path="/library/metadata/matches")
        resp = asyncio.run(match(req))
        assert resp.status_code == 200
        data = json.loads(resp.body) if hasattr(resp, "body") else resp.content
        assert data["MediaContainer"]["size"] == 0

    def test_log_requests_logs_on_exception(self, caplog):
        req = _make_request(path="/boom")
        req.method = "GET"
        call_next = AsyncMock(side_effect=RuntimeError("boom"))

        with caplog.at_level(logging.INFO, logger="provider.main"):
            with pytest.raises(RuntimeError, match="boom"):
                asyncio.run(log_requests(req, call_next))

        records = [r for r in caplog.records if r.message == "HTTP request"]
        assert len(records) == 1
        assert records[0].status == 500
        assert records[0].path == "/boom"


class TestM12HostAuthAndBoundedLogging:
    """M12: configurable host, optional api_key auth middleware, bounded match logging."""

    @pytest.fixture(autouse=True)
    def _env_setup(self, monkeypatch):
        monkeypatch.setenv("S2P_STASH_URL", "http://localhost:9999")
        monkeypatch.setenv("S2P_STASH_API_KEY", "test-key")
        monkeypatch.delenv("S2P_HOST", raising=False)
        monkeypatch.delenv("S2P_API_KEY", raising=False)
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    def test_default_host_is_loopback(self):
        settings = ProviderSettings()
        assert settings.host == "127.0.0.1"
        assert settings.api_key == ""

    def test_host_configurable_via_env(self, monkeypatch):
        monkeypatch.setenv("S2P_HOST", "0.0.0.0")
        settings = ProviderSettings()
        assert settings.host == "0.0.0.0"

    def test_main_uses_settings_host(self):
        main_src = (REPO_ROOT / "provider" / "main.py").read_text()
        assert "host=settings.host" in main_src

    def test_auth_noop_when_api_key_unset(self):
        req = _make_request(path="/health")
        ok_resp = MagicMock(status_code=200)
        call_next = AsyncMock(return_value=ok_resp)

        resp = asyncio.run(verify_api_key(req, call_next))
        assert resp.status_code == 200
        call_next.assert_awaited_once()

    def test_auth_enforced_when_api_key_set(self, monkeypatch):
        monkeypatch.setenv("S2P_API_KEY", "secret-123")
        get_settings.cache_clear()
        ok_resp = MagicMock(status_code=200)

        # Missing header -> 401
        call_next = AsyncMock(return_value=ok_resp)
        resp = asyncio.run(verify_api_key(_make_request(path="/health"), call_next))
        assert resp.status_code == 401
        call_next.assert_not_called()

        # Wrong header -> 401
        resp = asyncio.run(
            verify_api_key(_make_request(headers={"X-API-Key": "wrong"}), call_next)
        )
        assert resp.status_code == 401
        call_next.assert_not_called()

        # Valid X-API-Key -> 200
        resp = asyncio.run(
            verify_api_key(_make_request(headers={"X-API-Key": "secret-123"}), call_next)
        )
        assert resp.status_code == 200

        # Valid Bearer token -> 200
        resp = asyncio.run(
            verify_api_key(
                _make_request(headers={"Authorization": "Bearer secret-123"}), call_next
            )
        )
        assert resp.status_code == 200
        assert call_next.await_count == 2

    def test_match_logs_only_bounded_allowlisted_fields(self, caplog):
        long_name = "x" * 500
        payload = {
            "filename": long_name,
            "title": "Scene Title",
            "year": 2025,
            "secret_token": "should-not-be-logged",
            "nested": {"a": 1},
        }
        req = _make_request(body=payload, path="/library/metadata/matches")
        with caplog.at_level(logging.INFO, logger="provider.routes.match"):
            resp = asyncio.run(match(req))
        assert resp.status_code == 200

        records = [r for r in caplog.records if r.message == "Match request received"]
        assert len(records) == 1
        rec = records[0]
        assert not hasattr(rec, "body")
        assert not hasattr(rec, "secret_token")
        assert not hasattr(rec, "nested")
        assert rec.title == "Scene Title"
        assert rec.year == 2025
        assert len(rec.media_filename) == 200


class TestM13SceneExtractorGuards:
    """M13: isinstance(..., dict) guards in extract_scene_metadata & get_scene_file_path."""

    def test_extract_scene_metadata_ignores_non_dict_nested_items(self):
        scene = {
            "title": "Test",
            "studio": "not-a-dict",
            "performers": ["Alice", None, 123, {"name": "Bob"}],
            "tags": ["Tag1", None, {"name": "Tag2"}],
            "paths": "not-a-dict",
        }
        result = extract_scene_metadata(scene)
        assert result["studio"] is None
        assert result["performers"] == ["Bob"]
        assert result["tags"] == ["Tag2"]
        assert "poster_url" not in result

    def test_background_is_the_screenshot_not_the_preview_video(self):
        """paths.preview is an MP4 clip (403 when not generated), never an image."""
        result = extract_scene_metadata({
            "paths": {
                "screenshot": "http://stash/scene/1/screenshot?t=1",
                "preview": "http://stash/scene/1/preview",
            },
        })
        assert result["poster_url"] == "http://stash/scene/1/screenshot?t=1"
        assert result["background_url"] == "http://stash/scene/1/screenshot?t=1"

    def test_no_background_from_a_preview_alone(self):
        result = extract_scene_metadata({"paths": {"preview": "http://stash/scene/1/preview"}})
        assert "poster_url" not in result
        assert "background_url" not in result

    @pytest.mark.parametrize(
        "files,expected",
        [
            ([], None),
            ([None], None),
            (["/path/to/file.mp4"], None),
            ([{"path": "/path/to/file.mp4"}], "/path/to/file.mp4"),
        ],
    )
    def test_get_scene_file_path_guards_non_dict_first_item(self, files, expected):
        assert get_scene_file_path({"files": files}) == expected


class TestM14ReleaseDriftIncludesSharedLib:
    """M14: release-drift.yml PACKAGED_PATHS includes shared_lib/."""

    def test_release_drift_packaged_paths_includes_shared_lib(self):
        workflow_text = (REPO_ROOT / ".github" / "workflows" / "release-drift.yml").read_text()
        packaged_line = next(
            (line for line in workflow_text.splitlines() if "PACKAGED_PATHS=" in line),
            None,
        )
        assert packaged_line is not None
        assert "shared_lib/" in packaged_line


class TestL3PollIntervalDocAndMaxTags:
    """L3: Stash2Plex.yml poll_interval doc default is 1.0 and MAX_TAGS is 100."""

    def test_stash2plex_yml_poll_interval_default_doc_is_1_0(self):
        manifest = yaml.safe_load((REPO_ROOT / "Stash2Plex.yml").read_text())
        desc = manifest["settings"]["poll_interval"]["description"]
        assert "default: 1.0" in desc

    def test_max_tags_is_100(self):
        assert MAX_TAGS == 100
        assert PLEX_LIMITS["tags_count"] == 100


class TestL4DeadBlockRemovedAndWarnNormalized:
    """L4: dead FileNotFoundError block removed from get_settings & warn->warning normalized."""

    def test_get_settings_has_no_dead_filenotfound_block(self):
        src = inspect.getsource(get_settings)
        assert "FileNotFoundError" not in src
        assert "model_construct" not in src

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("warn", "warning"),
            ("WARN", "warning"),
            ("Warning", "warning"),
            ("INFO", "info"),
            ("debug", "debug"),
        ],
    )
    def test_normalize_uvicorn_log_level(self, raw, expected):
        assert _normalize_uvicorn_log_level(raw) == expected
