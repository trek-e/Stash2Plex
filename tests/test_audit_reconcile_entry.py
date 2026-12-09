"""Regression tests for all 10 audit findings in reconcile-entry."""

import io
import json
import os
import time
import urllib.parse
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest

from reconciliation.detector import (
    GapDetector,
    _plex_has_meaningful_metadata_for_gap_check,
)
from reconciliation.engine import GapDetectionEngine, GapDetectionResult
from reconciliation.runner import ReconciliationRunner
from reconciliation.scheduler import ReconciliationScheduler, ReconciliationState
from shared_lib.prefix_path_map import (
    map_plex_to_stash,
    map_stash_to_plex,
    parse_prefix_mappings,
)


# =============================================================================
# H1: Auto-reconcile interval/scope not shadowed by startup check
# =============================================================================


def test_h1_interval_not_shadowed_by_startup_after_two_hours(tmp_path):
    """After 2 hours on daily/7days, startup (1h) must NOT shadow daily interval."""
    scheduler = ReconciliationScheduler(str(tmp_path))
    # Last run was 2 hours ago -> > 1h (startup threshold) but < 24h (daily)
    scheduler.save_state(ReconciliationState(last_run_time=time.time() - 7200, run_count=1))

    mock_config = MagicMock()
    mock_config.reconcile_interval = "daily"
    mock_config.reconcile_scope = "7days"

    with patch("Stash2Plex.config", mock_config), \
         patch("Stash2Plex.stash_interface", MagicMock()), \
         patch("Stash2Plex.queue_manager", MagicMock()), \
         patch("Stash2Plex.get_plugin_data_dir", return_value=str(tmp_path)), \
         patch("reconciliation.runner.GapDetectionEngine") as mock_engine:

        from Stash2Plex import maybe_auto_reconcile
        maybe_auto_reconcile()

        # Neither daily nor startup should run; daily is not due yet
        mock_engine.assert_not_called()


def test_h1_interval_runs_configured_scope_when_due(tmp_path):
    """When daily/7days is due (25h elapsed), interval trigger runs recent_7days."""
    scheduler = ReconciliationScheduler(str(tmp_path))
    scheduler.save_state(ReconciliationState(last_run_time=time.time() - 90000, run_count=1))

    mock_config = MagicMock()
    mock_config.reconcile_interval = "daily"
    mock_config.reconcile_scope = "7days"

    mock_result = GapDetectionResult(scenes_checked=10)
    mock_engine_instance = MagicMock()
    mock_engine_instance.run.return_value = mock_result

    with patch("Stash2Plex.config", mock_config), \
         patch("Stash2Plex.stash_interface", MagicMock()), \
         patch("Stash2Plex.queue_manager", MagicMock()), \
         patch("Stash2Plex.get_plugin_data_dir", return_value=str(tmp_path)), \
         patch("reconciliation.runner.GapDetectionEngine", return_value=mock_engine_instance):

        from Stash2Plex import maybe_auto_reconcile
        maybe_auto_reconcile()

        mock_engine_instance.run.assert_called_once_with(scope="recent_7days")


# =============================================================================
# H2: Prefix path mapping normalization, segment boundaries, Windows/UNC case
# =============================================================================


def test_h2_backslash_normalization_and_trailing_slash():
    mappings = parse_prefix_mappings(r"C:\Plex\Media\ => /stash/media/ ; /a/b/ => /x/y/")
    assert mappings == [("C:/Plex/Media", "/stash/media"), ("/a/b", "/x/y")]
    assert map_plex_to_stash(r"C:\Plex\Media\scene1.mp4", mappings) == "/stash/media/scene1.mp4"
    assert map_stash_to_plex("/x/y/scene2.mp4", mappings) == "/a/b/scene2.mp4"


def test_h2_segment_boundary_enforced():
    mappings = parse_prefix_mappings("/media/vid=>/stash/vid")
    assert map_plex_to_stash("/media/videos/scene.mp4", mappings) == "/media/videos/scene.mp4"
    assert map_plex_to_stash("/media/vid/scene.mp4", mappings) == "/stash/vid/scene.mp4"
    assert map_plex_to_stash("/media/vid", mappings) == "/stash/vid"


def test_h2_case_insensitive_windows_drive_and_unc():
    mappings = parse_prefix_mappings(r"c:\Media\Videos=>/data/videos; \\NAS\Share=>/mnt/share")
    assert map_plex_to_stash(r"C:\media\VIDEOS\sub\clip.mp4", mappings) == "/data/videos/sub/clip.mp4"
    assert map_plex_to_stash(r"\\nas\SHARE\movies\clip.mp4", mappings) == "/mnt/share/movies/clip.mp4"


def test_h2_case_sensitive_posix():
    mappings = parse_prefix_mappings("/media/videos=>/stash/videos")
    assert map_plex_to_stash("/Media/Videos/clip.mp4", mappings) == "/Media/Videos/clip.mp4"


# =============================================================================
# H3 & L1: _process_scene_batch skips up-to-date synced scenes & invalid IDs
# =============================================================================


def test_h3_skips_matcher_for_uptodate_synced_scene(tmp_path):
    mock_stash = MagicMock()
    mock_config = MagicMock()
    mock_config.reconcile_batch_size = 100
    mock_config.debug_logging = False

    engine = GapDetectionEngine(mock_stash, mock_config, str(tmp_path), queue_manager=None)

    scenes = [
        {
            "id": "10",
            "title": "Up to date",
            "updated_at": "2026-02-10T12:00:00Z",
            "files": [{"path": "/media/uptodate.mp4"}],
        },
        {
            "id": "11",
            "title": "Stale",
            "updated_at": "2026-02-12T12:00:00Z",
            "files": [{"path": "/media/stale.mp4"}],
        },
    ]
    sync_timestamps = {
        10: datetime(2026, 2, 11, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
        11: datetime(2026, 2, 11, 0, 0, 0, tzinfo=timezone.utc).timestamp(),
    }
    plex_items_metadata = {}
    matched_paths = set()

    with patch("plex.matcher.find_plex_items_with_confidence") as mock_matcher:
        mock_matcher.return_value = (MagicMock(), None, [])
        engine._process_scene_batch(
            scenes,
            sync_timestamps,
            {"Movies": MagicMock()},
            MagicMock(),
            MagicMock(),
            plex_items_metadata,
            matched_paths,
        )

        # Only scene 11 (stale) should trigger matcher; scene 10 is up-to-date
        assert mock_matcher.call_count == 1
        assert mock_matcher.call_args[0][1] == "/media/stale.mp4"
        assert "/media/uptodate.mp4" in matched_paths


def test_l1_invalid_scene_id_skipped_gracefully(tmp_path):
    engine = GapDetectionEngine(MagicMock(), MagicMock(), str(tmp_path), queue_manager=None)
    scenes = [
        {"id": None, "files": [{"path": "/media/none.mp4"}]},
        {"id": "not-an-int", "files": [{"path": "/media/bad.mp4"}]},
    ]
    matched_paths = set()
    with patch("plex.matcher.find_plex_items_with_confidence") as mock_matcher:
        engine._process_scene_batch(
            scenes, {}, {"Movies": MagicMock()}, MagicMock(), MagicMock(), {}, matched_paths
        )
        mock_matcher.assert_not_called()
        assert matched_paths == set()


# =============================================================================
# M1: missing_metadata fetches unmatched paths once and filters unconditionally
# =============================================================================


def test_m1_missing_metadata_starts_from_plex_unmatched_and_queues_gaps(tmp_path):
    """missing_metadata lists only Plex's unmatched files, looks only those
    up in Stash, and turns the ones with Stash metadata into gaps. (It used
    to fetch every Stash scene first, and crashed on an undefined name once
    any unmatched file was found.)"""
    from plex.inventory import PlexFile
    from reconciliation.plex_first import PlexFirstResult

    with_metadata = {"id": "1", "title": "Scene 1", "studio": {"name": "Studio"},
                     "files": [{"path": "/media/scene1.mp4"}]}
    bare = {"id": "2", "title": "Scene 2", "files": [{"path": "/media/scene2.mp4"}]}
    listing = PlexFirstResult(
        scenes=[with_metadata, bare],
        plex_files={
            "/media/scene1.mp4": [PlexFile("Movies", "/library/metadata/1", "/media/scene1.mp4", {})],
            "/media/scene2.mp4": [PlexFile("Movies", "/library/metadata/2", "/media/scene2.mp4", {})],
        },
        plex_file_count=2, not_in_stash=0, libraries=["Movies"],
    )
    mock_stash = MagicMock()
    engine = GapDetectionEngine(mock_stash, MagicMock(), str(tmp_path), queue_manager=None)

    with patch("reconciliation.plex_first.collect", return_value=listing) as collect:
        result = engine.run(scope="missing_metadata")

    collect.assert_called_once()
    assert collect.call_args.kwargs["unmatched_only"] is True
    mock_stash.find_scenes.assert_not_called()
    assert result.errors == []
    assert result.scenes_checked == 2
    assert result.empty_metadata_count == 1


def test_m1b_unmatched_filter_off_judges_emptiness_from_the_listing(tmp_path, monkeypatch):
    """With STASH2PLEX_RECONCILE_USE_PLEX_UNMATCHED=0 every Plex file is
    listed; only items whose listed metadata is empty become gaps."""
    from plex.inventory import PlexFile
    from reconciliation.plex_first import PlexFirstResult

    monkeypatch.setenv("STASH2PLEX_RECONCILE_USE_PLEX_UNMATCHED", "0")
    scenes = [
        {"id": "1", "title": "S1", "studio": {"name": "Studio"}, "files": [{"path": "/media/1.mp4"}]},
        {"id": "2", "title": "S2", "studio": {"name": "Studio"}, "files": [{"path": "/media/2.mp4"}]},
    ]
    listing = PlexFirstResult(
        scenes=scenes,
        plex_files={
            "/media/1.mp4": [PlexFile("Movies", "/library/metadata/1", "/media/1.mp4", {})],
            "/media/2.mp4": [PlexFile("Movies", "/library/metadata/2", "/media/2.mp4", {"studio": "Studio"})],
        },
        plex_file_count=2, not_in_stash=0, libraries=["Movies"],
    )
    engine = GapDetectionEngine(MagicMock(), MagicMock(), str(tmp_path), queue_manager=None)
    with patch("reconciliation.plex_first.collect", return_value=listing) as collect:
        result = engine.run(scope="missing_metadata")

    assert collect.call_args.kwargs["unmatched_only"] is False
    assert result.empty_metadata_count == 1


# =============================================================================
# M2: the Plex listing sends the token in a header and follows pagination
# =============================================================================


def test_m2_plex_listing_header_and_pagination():
    from plex.inventory import PlexSection, iter_files

    page1_xml = (
        b'<MediaContainer size="1" totalSize="2" offset="0">'
        b'<Video ratingKey="1"><Media><Part file="/media/p1.mp4"/></Media></Video>'
        b'</MediaContainer>'
    )
    page2_xml = (
        b'<MediaContainer size="1" totalSize="2" offset="1">'
        b'<Video ratingKey="2"><Media><Part file="/media/p2.mp4"/></Media></Video>'
        b'</MediaContainer>'
    )
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append((url, dict(params), dict(headers)))
        resp = MagicMock()
        resp.content = page1_xml if params["X-Plex-Container-Start"] == 0 else page2_xml
        return resp

    session = MagicMock()
    session.get.side_effect = fake_get
    section = PlexSection("1", "Movies", "movie", ["/media"])
    files = list(iter_files("http://plex.local:32400", "secret-token-xyz", [section],
                            unmatched_only=True, session=session, page_size=1))

    assert [f.path for f in files] == ["/media/p1.mp4", "/media/p2.mp4"]
    assert len(seen) == 2
    for url, params, headers in seen:
        assert "secret-token-xyz" not in url
        assert "X-Plex-Token" not in params
        assert headers["X-Plex-Token"] == "secret-token-xyz"
        assert params["unmatched"] == 1


# =============================================================================
# M3: UTC timestamps for Stash GQL filters and naive ISO strings
# =============================================================================


def test_m3_stash_gql_filters_use_utc_z(tmp_path):
    mock_stash = MagicMock()
    mock_stash.find_scenes.return_value = []
    engine = GapDetectionEngine(mock_stash, MagicMock(), str(tmp_path), queue_manager=None)

    engine._fetch_stash_scenes("recent")
    f_arg = mock_stash.find_scenes.call_args.kwargs["f"]
    assert f_arg["created_at"]["value"].endswith("Z")

    from Stash2Plex import _fetch_scenes_for_sync
    _fetch_scenes_for_sync("recent", mock_stash)
    f_sync = mock_stash.find_scenes.call_args.kwargs["f"]
    assert f_sync["updated_at"]["value"].endswith("Z")


def test_m3_detect_stale_syncs_treats_naive_iso_as_utc():
    detector = GapDetector()
    # 12:00:00 naive -> treated as 12:00:00Z
    scenes = [{"id": 1, "updated_at": "2026-02-10T12:00:00"}]
    # Synced at 12:30:00Z -> NOT stale
    sync_ts = {1: datetime(2026, 2, 10, 12, 30, 0, tzinfo=timezone.utc).timestamp()}
    assert detector.detect_stale_syncs(scenes, sync_ts) == []

    # Synced at 11:30:00Z -> IS stale
    sync_ts_older = {1: datetime(2026, 2, 10, 11, 30, 0, tzinfo=timezone.utc).timestamp()}
    gaps = detector.detect_stale_syncs(scenes, sync_ts_older)
    assert len(gaps) == 1


# =============================================================================
# M4: _plex_has_meaningful_metadata_for_gap_check includes date/originallyAvailableAt
# =============================================================================


def test_m4_date_only_plex_metadata_is_meaningful():
    assert _plex_has_meaningful_metadata_for_gap_check({"date": "2026-01-15"}) is True
    assert _plex_has_meaningful_metadata_for_gap_check({"originallyAvailableAt": "2026-01-15"}) is True

    detector = GapDetector()
    scenes = [{"id": 1, "date": "2026-01-15", "files": [{"path": "/media/date_only.mp4"}]}]
    plex_meta = {"/media/date_only.mp4": {"studio": None, "performers": [], "tags": [], "details": None, "date": "2026-01-15"}}
    assert detector.detect_empty_metadata(scenes, plex_meta) == []


# =============================================================================
# M5: Unified .lock file & runner skips record_run on errors
# =============================================================================


def test_m5_scheduler_uses_lock_file_and_runner_skips_on_errors(tmp_path):
    scheduler = ReconciliationScheduler(str(tmp_path))
    scheduler.save_state(ReconciliationState(last_run_time=100.0, run_count=1))
    assert os.path.exists(scheduler.state_path + ".lock")

    loaded = scheduler.load_state()
    assert loaded.last_run_time == 100.0

    # Runner with non-empty errors must NOT advance last_run_time
    mock_engine = MagicMock()
    mock_engine.run.return_value = GapDetectionResult(errors=["Plex down"])

    with patch("reconciliation.runner.GapDetectionEngine", return_value=mock_engine):
        runner = ReconciliationRunner(MagicMock(), MagicMock(), str(tmp_path))
        result = runner.run(scope="recent")

    assert result.errors == ["Plex down"]
    after = scheduler.load_state()
    assert after.last_run_time == 100.0
    assert after.run_count == 1


# =============================================================================
# M6: DirectStashInterface & fetch_plugin_settings_direct fixes
# =============================================================================


def test_m6_direct_stash_interface_and_fetch_settings():
    from Stash2Plex import DirectStashInterface, fetch_plugin_settings_direct

    # Both 'ApiKey' and 'apiKey' supported
    dsi_lower = DirectStashInterface({"Scheme": "http", "Host": "localhost", "Port": 9999, "apiKey": "k-lower"})
    assert dsi_lower._headers["ApiKey"] == "k-lower"

    dsi_upper = DirectStashInterface({"Scheme": "http", "Host": "localhost", "Port": 9999, "ApiKey": "k-upper"})
    assert dsi_upper._headers["ApiKey"] == "k-upper"

    # _gql guards data['data'] == None
    def fake_urlopen_null(req, timeout=10):
        return io.BytesIO(b'{"data": null}')

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_null):
        assert dsi_lower._gql("{ configuration { plugins } }") == {}

    # find_scenes passes timeout=30 and merges filter into variables['filter']
    captured = {}

    def fake_gql(query, variables=None, timeout=10):
        captured["variables"] = variables
        captured["timeout"] = timeout
        return {"findScenes": {"count": 0, "scenes": []}}

    with patch.object(dsi_lower, "_gql", side_effect=fake_gql):
        dsi_lower.find_scenes(filter={"sort": "created_at", "direction": "DESC"})

    assert captured["timeout"] == 30
    assert captured["variables"]["filter"]["sort"] == "created_at"
    assert captured["variables"]["filter"]["direction"] == "DESC"
    assert captured["variables"]["filter"]["per_page"] == 1000
    assert captured["variables"]["filter"]["page"] == 1

    # fetch_plugin_settings_direct supports lowercase 'apiKey' and data=None
    seen_req = {}

    def fake_urlopen_settings(req, timeout=5):
        seen_req["apikey"] = req.get_header("Apikey")
        return io.BytesIO(b'{"data": {"configuration": {"plugins": {"Stash2Plex": {"plex_url": "http://x"}}}}}')

    with patch("urllib.request.urlopen", side_effect=fake_urlopen_settings):
        settings = fetch_plugin_settings_direct({"Scheme": "http", "Host": "localhost", "Port": 9999, "apiKey": "k2"})
    assert seen_req["apikey"] == "k2"
    assert settings == {"plex_url": "http://x"}
