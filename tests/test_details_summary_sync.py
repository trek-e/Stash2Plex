"""
Regression tests for GitHub issue #27: Stash details -> Plex summary sync.

Covers:
1. Core field `.locked = 1` flags sent alongside `.value` on set and clear
   (summary, title, studio, tagline, originallyAvailableAt).
2. `preserve_plex_edits=True` still skips `summary` when Plex already has one.
3. Non-deferred `on_scene_update` with `details: ""` or `details: None`
   preserves `'details': None` in the queued job.
4. `_validate_edit_result` mismatches after `plex_item.reload()` log via
   `log_warn` rather than being silently swallowed at debug level.
"""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from hooks.handlers import on_scene_update
from validation.config import Stash2PlexConfig
from worker.processor import SyncWorker


@pytest.fixture
def worker(mock_queue_manager, mock_dlq, tmp_path):
    """Create a SyncWorker with default config for core edit tests."""
    config = Stash2PlexConfig(
        plex_url="http://localhost:32400",
        plex_token="test-token",
        preserve_plex_edits=False,
    )
    return SyncWorker(
        queue_manager=mock_queue_manager,
        dlq=mock_dlq,
        config=config,
        data_dir=str(tmp_path),
    )


def _blank_plex_item():
    """Return a MagicMock Plex item with empty core fields and empty collections."""
    item = MagicMock()
    item.title = ""
    item.studio = ""
    item.summary = ""
    item.tagline = ""
    item.originallyAvailableAt = None
    item.actors = []
    item.genres = []
    item.collections = []
    return item


class TestCoreFieldLocks:
    """Verify `.locked = 1` is sent whenever a core field `.value` is edited."""

    def test_summary_set_sends_summary_locked_1(self, worker):
        """Setting summary sends both summary.value and summary.locked=1."""
        item = _blank_plex_item()
        item.title = "Existing Title"

        worker._update_metadata(item, {"details": "Scene description"})

        assert len(item.edit.call_args_list) >= 1
        edits = item.edit.call_args_list[0].kwargs
        assert edits["summary.value"] == "Scene description"
        assert edits["summary.locked"] == 1

    def test_summary_clear_sends_summary_locked_1(self, worker):
        """Clearing summary sends summary.value='' and summary.locked=1."""
        item = _blank_plex_item()
        item.title = "Existing Title"
        item.summary = "Old summary"

        worker._update_metadata(item, {"details": None})

        assert len(item.edit.call_args_list) >= 1
        edits = item.edit.call_args_list[0].kwargs
        assert edits["summary.value"] == ""
        assert edits["summary.locked"] == 1

    def test_other_core_fields_send_locked_1_when_edited(self, worker):
        """title, studio, tagline, and originallyAvailableAt send .locked=1 on edit."""
        item = _blank_plex_item()

        worker._update_metadata(
            item,
            {
                "title": "New Title",
                "studio": "New Studio",
                "details": "New Summary",
                "tagline": "New Tagline",
                "date": "2025-02-14",
            },
        )

        assert len(item.edit.call_args_list) >= 1
        edits = item.edit.call_args_list[0].kwargs
        assert edits["title.value"] == "New Title"
        assert edits["title.locked"] == 1
        assert edits["studio.value"] == "New Studio"
        assert edits["studio.locked"] == 1
        assert edits["summary.value"] == "New Summary"
        assert edits["summary.locked"] == 1
        assert edits["tagline.value"] == "New Tagline"
        assert edits["tagline.locked"] == 1
        assert edits["originallyAvailableAt.value"] == "2025-02-14"
        assert edits["originallyAvailableAt.locked"] == 1

    def test_other_core_fields_send_locked_1_when_cleared(self, worker):
        """Clearing studio, tagline, and date sends .locked=1 alongside ''."""
        item = _blank_plex_item()
        item.title = "Keep Title"
        item.studio = "Old Studio"
        item.tagline = "Old Tagline"
        item.originallyAvailableAt = datetime(2024, 1, 1)

        worker._update_metadata(
            item,
            {
                "studio": "",
                "tagline": "",
                "date": "",
            },
        )

        assert len(item.edit.call_args_list) >= 1
        edits = item.edit.call_args_list[0].kwargs
        assert edits["studio.value"] == ""
        assert edits["studio.locked"] == 1
        assert edits["tagline.value"] == ""
        assert edits["tagline.locked"] == 1
        assert edits["originallyAvailableAt.value"] == ""
        assert edits["originallyAvailableAt.locked"] == 1
        assert "title.locked" not in edits
        assert "summary.locked" not in edits

    def test_preserve_plex_edits_skips_existing_summary(self, worker):
        """preserve_plex_edits=True skips summary when Plex already has one."""
        worker.config.preserve_plex_edits = True
        item = _blank_plex_item()
        item.title = "Existing Title"
        item.summary = "Existing Plex Summary"

        worker._update_metadata(item, {"details": "New Stash Details"})

        item.edit.assert_not_called()


class TestNonDeferredDetailsClear:
    """Verify non-deferred on_scene_update preserves cleared details."""

    @pytest.mark.parametrize("cleared_value", ["", None])
    def test_on_scene_update_preserves_cleared_details_as_none(
        self, cleared_value, mock_queue_manager, mocker
    ):
        """Clearing details on non-deferred on_scene_update queues 'details': None."""
        mocker.patch("hooks.handlers.is_scan_running", return_value=False)
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "42",
                "title": "Scene Title",
                "details": "",
                "files": [{"path": "/media/scene42.mp4"}],
                "studio": {"id": "1", "name": "Test Studio"},
                "performers": [],
                "tags": [],
                "paths": {},
            }
        }

        result = on_scene_update(
            scene_id=42,
            update_data={"title": "Scene Title", "details": cleared_value},
            queue_manager=mock_queue_manager,
            stash=mock_stash,
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()
        queued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert "details" in queued_data
        assert queued_data["details"] is None


class TestReloadMismatchWarning:
    """Verify post-reload validation mismatches are logged at warning level."""

    def test_validate_edit_result_mismatch_logs_warning(self, worker):
        """If Plex drops summary after reload, _update_metadata logs a warning."""
        item = _blank_plex_item()
        item.title = "Test Title"

        def drop_summary_on_reload():
            item.summary = ""

        item.reload.side_effect = drop_summary_on_reload

        with patch("worker.processor.log_warn") as mock_warn:
            worker._update_metadata(item, {"details": "Expected summary text"})

        assert any(
            "summary" in str(call) for call in mock_warn.call_args_list
        ), f"Expected summary mismatch warning, got: {mock_warn.call_args_list}"
