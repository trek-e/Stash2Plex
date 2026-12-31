"""
Unit tests for hooks/handlers.py.

Tests hook handler filtering, validation, and enqueueing with mocked dependencies.
Covers requires_plex_sync, is_scan_running, and on_scene_update.
"""

import pytest
from unittest.mock import MagicMock

from sync_queue.operations import EnqueueResult

# Import functions under test
from hooks.handlers import (
    requires_plex_sync,
    is_scan_running,
    on_scene_update,
)


# =============================================================================
# TestRequiresStash2Plex - Helper function for filtering sync-worthy updates
# =============================================================================

class TestRequiresStash2Plex:
    """Tests for requires_plex_sync helper function."""

    def test_title_triggers_sync(self):
        """Title update should trigger sync."""
        assert requires_plex_sync({"title": "New Title"}) is True

    def test_details_triggers_sync(self):
        """Details update should trigger sync."""
        assert requires_plex_sync({"details": "New description"}) is True

    def test_studio_id_triggers_sync(self):
        """studio_id update should trigger sync."""
        assert requires_plex_sync({"studio_id": 1}) is True

    def test_performer_ids_triggers_sync(self):
        """performer_ids update should trigger sync."""
        assert requires_plex_sync({"performer_ids": [1, 2, 3]}) is True

    def test_tag_ids_triggers_sync(self):
        """tag_ids update should trigger sync."""
        assert requires_plex_sync({"tag_ids": [1]}) is True

    def test_rating100_triggers_sync(self):
        """rating100 update should trigger sync."""
        assert requires_plex_sync({"rating100": 80}) is True

    def test_date_triggers_sync(self):
        """date update should trigger sync."""
        assert requires_plex_sync({"date": "2024-01-15"}) is True

    def test_rating_triggers_sync(self):
        """rating update should trigger sync."""
        assert requires_plex_sync({"rating": 4}) is True

    def test_studio_triggers_sync(self):
        """studio update should trigger sync."""
        assert requires_plex_sync({"studio": {"name": "Studio"}}) is True

    def test_performers_triggers_sync(self):
        """performers update should trigger sync."""
        assert requires_plex_sync({"performers": [{"name": "Actor"}]}) is True

    def test_tags_triggers_sync(self):
        """tags update should trigger sync."""
        assert requires_plex_sync({"tags": [{"name": "Tag"}]}) is True

    def test_play_count_not_sync(self):
        """play_count should not trigger sync."""
        assert requires_plex_sync({"play_count": 5}) is False

    def test_empty_update_not_sync(self):
        """Empty update should not trigger sync."""
        assert requires_plex_sync({}) is False

    def test_irrelevant_fields_not_sync(self):
        """Irrelevant fields should not trigger sync."""
        assert requires_plex_sync({"view_history": [], "o_counter": 3}) is False

    def test_multiple_sync_fields_trigger_sync(self):
        """Multiple sync fields should trigger sync."""
        assert requires_plex_sync({"title": "Test", "rating100": 80}) is True

    def test_mixed_fields_trigger_sync_if_any_match(self):
        """Mix of sync and non-sync fields should trigger if any sync field present."""
        assert requires_plex_sync({"play_count": 5, "title": "New Title"}) is True


# =============================================================================
# TestIsScanRunning - Scan detection function
# =============================================================================

class TestIsScanRunning:
    """Tests for is_scan_running helper function."""

    def test_returns_false_when_no_stash(self):
        """Returns False when stash is None."""
        assert is_scan_running(None) is False

    def test_returns_false_when_no_running_scan(self):
        """Returns False when no scan jobs are running."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "jobQueue": [
                {"status": "RUNNING", "description": "Import scenes"}
            ]
        }
        assert is_scan_running(mock_stash) is False

    def test_returns_true_when_scan_running(self):
        """Returns True when scan job is running."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "jobQueue": [
                {"status": "RUNNING", "description": "Scanning files..."}
            ]
        }
        assert is_scan_running(mock_stash) is True

    def test_returns_true_when_generate_running(self):
        """Returns True when generate job is running."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "jobQueue": [
                {"status": "RUNNING", "description": "Generate scene previews"}
            ]
        }
        assert is_scan_running(mock_stash) is True

    def test_returns_true_when_scan_ready(self):
        """Returns True when scan job is in READY state."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "jobQueue": [
                {"status": "READY", "description": "Scanning library"}
            ]
        }
        assert is_scan_running(mock_stash) is True

    def test_returns_false_when_auto_tag_running(self):
        """Auto Tag should NOT suppress syncs - returns False."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "jobQueue": [
                {"status": "RUNNING", "description": "Auto tag scenes"}
            ]
        }
        assert is_scan_running(mock_stash) is False

    def test_returns_false_on_gql_exception(self):
        """Returns False when GQL call fails."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.side_effect = Exception("Connection error")
        assert is_scan_running(mock_stash) is False

    def test_returns_false_when_queue_empty(self, mock_queue_manager):
        """Returns False when job queue is empty."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {"jobQueue": []}
        assert is_scan_running(mock_stash) is False

    def test_returns_false_when_result_none(self, mock_queue_manager):
        """Returns False when GQL returns None."""
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = None
        assert is_scan_running(mock_stash) is False


# =============================================================================
# TestOnSceneUpdate - Main handler function tests
# =============================================================================

class TestOnSceneUpdate:
    """Tests for on_scene_update handler function."""

    # -------------------------------------------------------------------------
    # Fixtures for on_scene_update tests
    # -------------------------------------------------------------------------

    @pytest.fixture
    def mock_stash_gql(self, mock_queue_manager):
        """Mock Stash interface with call_GQL returning scene data."""
        stash = MagicMock()
        stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "details": "Test description",
                "date": "2024-01-15",
                "rating100": 80,
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Test Studio"},
                "performers": [{"name": "Actor One"}, {"name": "Actor Two"}],
                "tags": [{"name": "Tag One"}],
                "paths": {
                    "screenshot": "http://stash/screenshot.jpg",
                    "preview": "http://stash/preview.mp4"
                }
            }
        }
        return stash

    @pytest.fixture
    def mock_validated_metadata(self, mock_queue_manager):
        """Mock validated metadata object."""
        validated = MagicMock()
        validated.title = "Test Scene"
        validated.scene_id = 123
        validated.details = "Test description"
        validated.rating100 = 80
        validated.date = "2024-01-15"
        validated.studio = "Test Studio"
        validated.performers = ["Actor One", "Actor Two"]
        validated.tags = ["Tag One"]
        return validated

    @pytest.fixture
    def mock_queue_manager(self):
        """Mock QueueManager that returns successful enqueue by default."""
        qm = MagicMock()
        qm.try_enqueue.return_value = EnqueueResult(enqueued=True, job={"scene_id": 123}, reason=None)
        return qm

    # -------------------------------------------------------------------------
    # Filter tests
    # -------------------------------------------------------------------------

    def test_filters_non_sync_events(self, mock_queue_manager):
        """Non-metadata updates (play_count) should return False."""
        result = on_scene_update(
            scene_id=123,
            update_data={"play_count": 5},
            queue_manager=mock_queue_manager,
            stash=None
        )

        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()

    def test_filters_during_scan(self, mock_queue_manager, mocker, mock_stash_gql):
        """Updates during active scan should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=True)

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()

    def test_identification_bypasses_scan_gate(self, mock_queue_manager, mocker, mock_stash_gql):
        """Identification events should bypass scan-running gate."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=True)

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "studio_id": "1", "performer_ids": ["1"]},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql,
            is_identification=True
        )

        assert result is True

    def test_identification_stash_ids_enqueue_deferred_job(self, mock_queue_manager, mocker):
        """Identification with stash_ids alone should enqueue a deferred job."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=True)

        result = on_scene_update(
            scene_id=123,
            update_data={"stash_ids": [{"stash_id": "abc"}]},
            queue_manager=mock_queue_manager,
            stash=None,
            is_identification=True,
            defer_scene_fetch=True,
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once_with(
            123,
            "metadata",
            {'identified': True, 'updated_at': None},
            dedup_recently_completed=False,
        )

    def test_filters_already_pending(self, mock_queue_manager, mocker, mock_stash_gql):
        """Scene already pending should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mock_queue_manager.try_enqueue.return_value = EnqueueResult(
            enqueued=False, job=None, reason="already_pending"
        )

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is False

    def test_filters_already_synced_timestamp(self, mock_queue_manager, mocker, mock_stash_gql):
        """Scene with newer sync timestamp should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)

        # Sync timestamps with recent sync
        sync_timestamps = {123: 9999999999.0}  # Far future timestamp

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "updated_at": 1000000000.0},
            queue_manager=mock_queue_manager,
            sync_timestamps=sync_timestamps,
            stash=mock_stash_gql
        )

        assert result is False

    def test_passes_filter_when_stash_updated_newer(self, mock_queue_manager, mocker, mock_stash_gql):
        """Scene updated after last sync should pass filter."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        # Sync timestamp in past
        sync_timestamps = {123: 1000000000.0}

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "updated_at": 2000000000.0},
            queue_manager=mock_queue_manager,
            sync_timestamps=sync_timestamps,
            stash=mock_stash_gql
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    # -------------------------------------------------------------------------
    # File path tests
    # -------------------------------------------------------------------------

    def test_returns_false_no_file_path(self, mock_queue_manager, mocker):
        """Scene without file path should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)

        # Stash returns scene without files
        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [],  # No files
                "studio": None,
                "performers": [],
                "tags": [],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is False

    def test_extracts_file_path_from_scene(self, mock_queue_manager, mocker, mock_stash_gql):
        """File path should be extracted from GQL response."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is True
        # Verify try_enqueue was called
        call_args = mock_queue_manager.try_enqueue.call_args
        assert call_args is not None

    # -------------------------------------------------------------------------
    # Validation tests
    # -------------------------------------------------------------------------

    def test_validates_metadata_before_enqueue(self, mock_queue_manager, mocker, mock_stash_gql):
        """validate_metadata should be called with correct data."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mock_validate = mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        on_scene_update(
            scene_id=123,
            update_data={"title": "New Title"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        mock_validate.assert_called_once()
        # Verify scene_id is in validation data
        call_args = mock_validate.call_args[0][0]
        assert call_args['scene_id'] == 123

    def test_enqueues_on_valid_metadata(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """Valid metadata should trigger enqueue."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_returns_false_on_title_validation_error(self, mock_queue_manager, mocker, mock_stash_gql):
        """Title validation error should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(None, "title is required and cannot be empty"))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Bad Title"},  # Non-empty to trigger validation
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()

    def test_continues_on_non_critical_validation_error(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """Non-critical validation errors should still enqueue with warning."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, "rating100 out of range"))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "rating100": 150},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    # -------------------------------------------------------------------------
    # Enqueue tests
    # -------------------------------------------------------------------------

    def test_enqueues_with_correct_structure(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """try_enqueue should be called with (scene_id, 'metadata', data)."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        mock_queue_manager.try_enqueue.assert_called_once()
        call_args = mock_queue_manager.try_enqueue.call_args
        # Verify positional args: (scene_id, update_type, data)
        assert call_args[0][0] == 123
        assert call_args[0][1] == "metadata"
        assert isinstance(call_args[0][2], dict)

    def test_returns_true_on_success(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """Successful enqueue should return True."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is True

    def test_returns_false_when_already_queued(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """Returns False when queue_manager reports scene already queued."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))
        mock_queue_manager.try_enqueue.return_value = EnqueueResult(
            enqueued=False, job=None, reason="recently_completed"
        )

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        assert result is False

    # -------------------------------------------------------------------------
    # Timing test
    # -------------------------------------------------------------------------

    def test_logs_warning_over_100ms(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata, capsys):
        """Execution over 100ms should log warning."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        # Mock time to simulate slow execution
        time_values = [0.0, 0.15]  # Start at 0, end at 150ms later
        mocker.patch('time.time', side_effect=time_values)

        on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        # Check stderr for warning about exceeding 100ms
        captured = capsys.readouterr()
        assert "exceeded 100ms" in captured.err or "100ms target" in captured.err

    # -------------------------------------------------------------------------
    # Edge case tests
    # -------------------------------------------------------------------------

    def test_handles_missing_studio(self, mock_queue_manager, mocker):
        """Scene without studio should be handled gracefully (syncs if other metadata present)."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=["Performer A"], tags=None
        ), None))

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": None,  # No studio
                "performers": [{"id": "1", "name": "Performer A"}],
                "tags": [],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_defers_sync_when_no_metadata(self, mock_queue_manager, mocker):
        """Scene with no metadata beyond title/path should defer sync (may still be identifying)."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": None,
                "performers": [],
                "tags": [],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()

    def test_handles_missing_performers(self, mock_queue_manager, mocker):
        """Scene without performers should be handled gracefully."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Studio"},
                "performers": [],  # No performers
                "tags": [{"name": "Tag"}],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True

    def test_handles_missing_tags(self, mock_queue_manager, mocker):
        """Scene without tags should be handled gracefully."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Studio"},
                "performers": [{"name": "Actor"}],
                "tags": [],  # No tags
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True

    def test_handles_missing_paths(self, mock_queue_manager, mocker):
        """Scene without paths should be handled gracefully."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Studio"},
                "performers": [],
                "tags": [],
                "paths": None  # No paths
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True

    def test_gql_fallback_to_callGraphQL(self, mock_queue_manager, mocker):
        """Fallback to _callGraphQL when call_GQL not available."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        # Create a mock stash without call_GQL so hasattr returns False
        mock_stash = MagicMock()
        del mock_stash.call_GQL
        mock_stash._callGraphQL.return_value = {
            "findScene": {
                "id": "123",
                "title": "Test Scene",
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Test Studio"},
                "performers": [{"name": "Actor One"}],
                "tags": [{"name": "Tag One"}],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True
        mock_stash._callGraphQL.assert_called_once()

    def test_gql_fallback_to_find_scene(self, mock_queue_manager, mocker):
        """Fallback to find_scene when GQL calls fail."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        mock_stash = MagicMock()
        mock_stash.call_GQL.side_effect = Exception("GQL failed")
        mock_stash.find_scene.return_value = {
            "id": "123",
            "title": "Test Scene",
            "files": [{"path": "/media/test.mp4"}],
            "studio": {"name": "Test Studio"},
            "performers": [{"name": "Actor One"}],
            "tags": [{"name": "Tag One"}],
            "paths": {}
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True
        mock_stash.find_scene.assert_called_once_with(123)

    def test_no_title_skips_validation(self, mock_queue_manager, mocker):
        """Missing title in update should skip validation and enqueue as-is."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mock_validate = mocker.patch('hooks.handlers.validate_metadata')

        mock_stash = MagicMock()
        mock_stash.call_GQL.return_value = {
            "findScene": {
                "id": "123",
                "title": None,  # No title in scene
                "files": [{"path": "/media/test.mp4"}],
                "studio": {"name": "Test Studio"},
                "performers": [{"name": "Actor One"}],
                "tags": [],
                "paths": {}
            }
        }

        result = on_scene_update(
            scene_id=123,
            update_data={"studio_id": 1},  # No title in update
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True
        # Validation should not be called when no title
        mock_validate.assert_not_called()
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_sync_timestamps_none_uses_current_time(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """When sync_timestamps is None, scene should pass filter."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            sync_timestamps=None,  # No timestamps
            stash=mock_stash_gql
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_preserves_extra_fields_from_update_data(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """Extra fields like studio_id should be preserved in enqueue data."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))

        on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "studio_id": 5, "performer_ids": [1, 2]},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        call_args = mock_queue_manager.try_enqueue.call_args
        enqueued_data = call_args[0][2]
        # Extra fields should be preserved
        assert "studio_id" in enqueued_data
        assert enqueued_data["studio_id"] == 5

    def test_stash_fetch_exception_handled(self, mock_queue_manager, mocker):
        """Exception during Stash fetch should be handled gracefully."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)

        mock_stash = MagicMock()
        mock_stash.call_GQL.side_effect = Exception("Network error")
        mock_stash.find_scene.side_effect = Exception("Also failed")

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        # Should return False since no file path could be obtained
        assert result is False

    def test_timestamp_fallback_when_updated_at_missing(self, mock_queue_manager, mocker, mock_stash_gql, mock_validated_metadata):
        """When sync_timestamps exists but updated_at is missing, use current time."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(mock_validated_metadata, None))
        mocker.patch('time.time', return_value=2000000000.0)

        # Sync timestamp in past, no updated_at in update_data
        sync_timestamps = {123: 1000000000.0}

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},  # No updated_at field
            queue_manager=mock_queue_manager,
            sync_timestamps=sync_timestamps,
            stash=mock_stash_gql
        )

        # Should pass filter since current time (2000000000) > last_synced (1000000000)
        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_stash_without_call_gql_or_callGraphQL(self, mock_queue_manager, mocker):
        """Stash without call_GQL or _callGraphQL should use find_scene."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch('hooks.handlers.validate_metadata', return_value=(MagicMock(
            title="Test Scene", scene_id=123, details=None, rating100=None,
            date=None, studio=None, performers=None, tags=None
        ), None))

        # Create a mock stash that has neither call_GQL nor _callGraphQL
        class MinimalStash:
            def find_scene(self, scene_id):
                return {
                    "id": "123",
                    "title": "Test Scene",
                    "files": [{"path": "/media/test.mp4"}],
                    "studio": {"name": "Test Studio"},
                    "performers": [{"name": "Actor One"}],
                    "tags": [{"name": "Tag One"}],
                    "paths": {}
                }

        mock_stash = MinimalStash()

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test"},
            queue_manager=mock_queue_manager,
            stash=mock_stash
        )

        assert result is True
        mock_queue_manager.try_enqueue.assert_called_once()

    def test_validation_returns_none_with_non_title_error(self, mock_queue_manager, mocker, mock_stash_gql):
        """Validation returning None with non-title error should return False."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        # Validation returns None (no validated object) with non-title error
        mocker.patch('hooks.handlers.validate_metadata', return_value=(None, "invalid date format"))

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test", "date": "not-a-date"},
            queue_manager=mock_queue_manager,
            stash=mock_stash_gql
        )

        # Should return False because validated is None
        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()


# =============================================================================
# TestOnSceneUpdateEmptyCollectionPropagation - Issue #9 hook-path regression
# =============================================================================
#
# These tests deliberately do NOT mock hooks.handlers.validate_metadata, so
# the real SyncMetadata model (and its sanitize_string_list field_validator)
# runs. That is the only way to reproduce the bug: sanitize_string_list
# collapses an emptied list ([]) to None, and on_scene_update previously only
# copied a field into the job data when it was not None — indistinguishable
# from a field the caller never mentioned.

class TestOnSceneUpdateEmptyCollectionPropagation:
    """Emptied studio/performers/tags must reach the job data as present-and-empty."""

    @pytest.fixture
    def mock_queue_manager(self):
        qm = MagicMock()
        qm.try_enqueue.return_value = EnqueueResult(enqueued=True, job={"scene_id": 123}, reason=None)
        return qm

    def _stash_returning(self, scene_overrides: dict):
        """Build a mock stash whose GQL findScene response is the given scene dict."""
        stash = MagicMock()
        base_scene = {
            "id": "123",
            "title": "Test Scene",
            "details": None,
            "date": None,
            "rating100": None,
            "files": [{"path": "/media/test.mp4"}],
            "studio": None,
            "performers": [],
            "tags": [],
            "paths": {},
        }
        base_scene.update(scene_overrides)
        stash.call_GQL.return_value = {"findScene": base_scene}
        return stash

    def test_tags_present_and_empty_enqueues_empty_list(self, mock_queue_manager, mocker):
        """Deleting the last tag must reach the job data as tags == [], not absent."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        stash = self._stash_returning({
            "details": "Some description",  # keeps has_meaningful_metadata satisfied
            "studio": {"name": "Studio"},
            "performers": [{"name": "Actor"}],
            "tags": [],  # deliberately emptied
        })

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            stash=stash,
        )

        assert result is True
        enqueued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert "tags" in enqueued_data
        assert enqueued_data["tags"] == []

    def test_performers_present_and_empty_enqueues_empty_list(self, mock_queue_manager, mocker):
        """Deleting the last performer must reach the job data as performers == []."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        stash = self._stash_returning({
            "details": "Some description",
            "studio": {"name": "Studio"},
            "performers": [],  # deliberately emptied
            "tags": [{"name": "Tag"}],
        })

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            stash=stash,
        )

        assert result is True
        enqueued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert "performers" in enqueued_data
        assert enqueued_data["performers"] == []

    def test_studio_explicitly_cleared_enqueues_present_empty(self, mock_queue_manager, mocker):
        """Clearing a scene's studio in Stash must reach the job data as present."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        stash = self._stash_returning({
            "studio": None,  # deliberately cleared
            "performers": [{"name": "Actor"}],
            "tags": [{"name": "Tag"}],
        })

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            stash=stash,
        )

        assert result is True
        enqueued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert "studio" in enqueued_data
        assert not enqueued_data["studio"]  # None or '' both signal "clear"

    def test_tags_never_mentioned_omits_key(self, mock_queue_manager, mocker):
        """A field the caller never mentioned must stay absent, not be cleared.

        This is the guard against over-clearing: extract_scene_metadata is
        mocked here to simulate a caller that genuinely never mentions
        studio/performers/tags, which must NOT be treated the same as an
        explicit removal.
        """
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        mocker.patch(
            'validation.scene_extractor.extract_scene_metadata',
            return_value={
                'title': 'Test Scene',
                'details': 'Some description',  # keeps has_meaningful_metadata satisfied
                'date': None,
                'rating100': None,
                # studio/performers/tags deliberately absent
            },
        )
        stash = self._stash_returning({})

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            stash=stash,
        )

        assert result is True
        enqueued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert "tags" not in enqueued_data
        assert "performers" not in enqueued_data
        assert "studio" not in enqueued_data

    def test_non_empty_values_pass_through(self, mock_queue_manager, mocker):
        """Populated studio/performers/tags still sync through as their sanitized values."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        stash = self._stash_returning({
            "studio": {"name": "Real Studio"},
            "performers": [{"name": "Actor One"}, {"name": "Actor Two"}],
            "tags": [{"name": "Tag One"}],
        })

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            stash=stash,
        )

        assert result is True
        enqueued_data = mock_queue_manager.try_enqueue.call_args[0][2]
        assert enqueued_data["studio"] == "Real Studio"
        assert enqueued_data["performers"] == ["Actor One", "Actor Two"]
        assert enqueued_data["tags"] == ["Tag One"]

    def test_never_synced_scene_with_no_metadata_still_skipped(self, mock_queue_manager, mocker):
        """Identify-race protection: a scene never synced before with no meaningful
        metadata beyond title/path must still be deferred, not enqueued."""
        mocker.patch('hooks.handlers.is_scan_running', return_value=False)
        stash = self._stash_returning({
            "details": None,
            "studio": None,
            "performers": [],
            "tags": [],
        })

        result = on_scene_update(
            scene_id=123,
            update_data={"title": "Test Scene"},
            queue_manager=mock_queue_manager,
            sync_timestamps={},  # scene_id 123 never synced before
            stash=stash,
        )

        assert result is False
        mock_queue_manager.try_enqueue.assert_not_called()


class TestSceneFetchDisambiguationAndPaths:
    """Handler passes performer_disambiguation and every file path through."""

    def _run(self, config):
        from unittest.mock import MagicMock
        from hooks.handlers import on_scene_update
        stash = MagicMock()
        stash.call_GQL.return_value = {'findScene': {
            'id': '5', 'title': 'T', 'studio': {'name': 'S'},
            'performers': [{'id': '1', 'name': 'Mike', 'disambiguation': '2'}],
            'files': [{'path': '/a.mp4'}, {'path': '/b.mp4'}],
        }}
        qm = MagicMock()
        on_scene_update(5, {'title': 'T'}, qm, stash=stash, config=config,
                        sync_timestamps={})
        return stash, qm.try_enqueue

    def test_query_requests_disambiguation(self):
        stash, _ = self._run(None)
        assert 'disambiguation' in stash.call_GQL.call_args[0][0]

    def test_disambiguation_and_file_paths(self):
        from types import SimpleNamespace
        _, enq = self._run(SimpleNamespace(performer_disambiguation=True))
        data = enq.call_args[0][2]
        assert data['performers'] == ['Mike (2)']
        assert data['file_paths'] == ['/a.mp4', '/b.mp4']
        assert data['path'] == '/a.mp4'

    def test_default_off(self):
        _, enq = self._run(None)
        data = enq.call_args[0][2]
        assert data['performers'] == ['Mike']


class TestDirectorHookHandling:
    def test_requires_plex_sync_accepts_director(self):
        from hooks.handlers import requires_plex_sync
        assert requires_plex_sync({'director': 'Jane Doe'}) is True

    def test_on_scene_update_passes_and_clears_director(self):
        from unittest.mock import MagicMock
        from hooks.handlers import on_scene_update
        stash = MagicMock()
        stash.call_GQL.return_value = {'findScene': {
            'id': '5', 'title': 'T', 'studio': {'name': 'S'},
            'director': 'Old Dir',
            'files': [{'path': '/a.mp4'}],
        }}
        qm = MagicMock()
        on_scene_update(5, {'title': 'T', 'director': 'Jane Doe, John Smith'}, qm,
                        stash=stash, sync_timestamps={1: 1.0})
        assert qm.try_enqueue.call_args[0][2]['director'] == ['Jane Doe', 'John Smith']

        qm.reset_mock()
        on_scene_update(5, {'title': 'T', 'director': ''}, qm,
                        stash=stash, sync_timestamps={5: 1.0})
        assert qm.try_enqueue.call_args[0][2]['director'] == []
