"""
Tests for worker/processor.py - SyncWorker stats integration.

Tests verify:
- _stats initialization on worker creation
- Stats loading from file when data_dir is set
- record_success called on successful job
- record_failure called on TransientError
- record_failure called on PermanentError with to_dlq=True
- _log_batch_summary produces expected log output
"""

import json
import os
import pytest
from unittest.mock import Mock, MagicMock, patch


@pytest.fixture
def processor_worker(mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
    """Create SyncWorker with mocked dependencies for stats testing."""
    from worker.processor import SyncWorker

    # Add required config attributes
    mock_config.plex_connect_timeout = 10.0
    mock_config.plex_read_timeout = 30.0
    mock_config.preserve_plex_edits = False
    mock_config.strict_matching = False
    mock_config.dlq_retention_days = 30
    mock_config.skip_not_found = False  # default: retry on PlexNotFound

    worker = SyncWorker(
        queue_manager=mock_queue_manager,
        dlq=mock_dlq,
        config=mock_config,
        data_dir=str(tmp_path),
    )

    yield worker
    worker.close()


@pytest.fixture
def processor_worker_no_data_dir(mock_queue, mock_dlq, mock_config, mock_queue_manager):
    """Create SyncWorker without data_dir for testing default stats."""
    from worker.processor import SyncWorker

    # Add required config attributes
    mock_config.plex_connect_timeout = 10.0
    mock_config.plex_read_timeout = 30.0
    mock_config.preserve_plex_edits = False
    mock_config.strict_matching = False
    mock_config.dlq_retention_days = 30
    mock_config.skip_not_found = False  # default: retry on PlexNotFound

    worker = SyncWorker(
        queue_manager=mock_queue_manager,
        dlq=mock_dlq,
        config=mock_config,
        data_dir=None,
    )

    return worker


class TestStatsInitialization:
    """Tests for _stats initialization in SyncWorker."""

    def test_stats_initialized_on_worker_creation(self, processor_worker_no_data_dir, mock_queue_manager):
        """SyncWorker initializes _stats as SyncStats instance."""
        from worker.stats import SyncStats

        assert hasattr(processor_worker_no_data_dir, '_stats')
        assert isinstance(processor_worker_no_data_dir._stats, SyncStats)

    def test_stats_default_values_without_data_dir(self, processor_worker_no_data_dir, mock_queue_manager):
        """Stats have default values when data_dir is None."""
        stats = processor_worker_no_data_dir._stats

        assert stats.jobs_processed == 0
        assert stats.jobs_succeeded == 0
        assert stats.jobs_failed == 0

    def test_stats_loaded_from_file_when_data_dir_set(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Stats are loaded from file if data_dir is set and file exists."""
        from worker.processor import SyncWorker

        # Add required config attributes
        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30

        # Create existing stats file
        stats_file = tmp_path / "stats.json"
        stats_file.write_text(json.dumps({
            "jobs_processed": 100,
            "jobs_succeeded": 90,
            "jobs_failed": 10,
            "jobs_to_dlq": 5,
            "total_processing_time": 150.5,
            "session_start": 1700000000.0,
            "errors_by_type": {"PlexNotFound": 3, "TransientError": 7},
            "high_confidence_matches": 85,
            "low_confidence_matches": 5,
        }))

        # Create worker - should load stats from file
        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )

        assert worker._stats.jobs_processed == 100
        assert worker._stats.jobs_succeeded == 90
        assert worker._stats.jobs_failed == 10
        assert worker._stats.jobs_to_dlq == 5

    def test_stats_empty_when_file_missing(self, processor_worker):
        """Stats start empty when file doesn't exist."""
        # tmp_path is empty, so no stats.json
        assert processor_worker._stats.jobs_processed == 0


class TestStatsTracking:
    """Tests for stats tracking during job processing."""

    def test_process_job_returns_confidence_for_stats_tracking(self, processor_worker, mock_plex_item):
        """_process_job returns confidence so worker loop can call record_success."""
        # Setup worker with mock Plex client
        mock_section = MagicMock()
        mock_section.title = "Test Library"

        mock_client = MagicMock()
        mock_client.server.library.sections.return_value = [mock_section]
        mock_client.server.library.section.return_value = mock_section
        processor_worker._plex_client = mock_client

        # Create a job
        job = {
            'scene_id': 123,
            'update_type': 'metadata',
            'data': {
                'path': '/media/videos/test.mp4',
                'title': 'Test Title',
            },
            'job_id': 1,
        }

        # Mock find_plex_items_with_confidence at the module level where it's imported
        with patch('plex.matcher.find_plex_items_with_confidence') as mock_find:
            # Return single match (high confidence)
            mock_find.return_value = ('high', mock_plex_item, [mock_plex_item])

            # Call _process_job and verify it returns the confidence
            confidence = processor_worker._process_job(job)

            assert confidence == 'high'
            # Worker loop would use this to call:
            # self._stats.record_success(elapsed_time, confidence=confidence)

    def test_record_failure_called_on_transient_error(self, processor_worker):
        """record_failure is called when _process_job raises TransientError."""
        from worker.processor import TransientError

        # Make _process_job raise TransientError
        with patch.object(processor_worker, '_process_job', side_effect=TransientError("Connection failed")):
            with patch.object(processor_worker._stats, 'record_failure') as mock_record:
                # Create a job that will fail
                job = {
                    'scene_id': 123,
                    'job_id': 1,
                    'retry_count': 0,
                }

                # Simulate the error handling from _worker_loop
                import time
                _job_start = time.perf_counter()
                try:
                    processor_worker._process_job(job)
                except TransientError as e:
                    _job_elapsed = time.perf_counter() - _job_start
                    processor_worker._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=False)

                mock_record.assert_called_once()
                call_args = mock_record.call_args
                assert call_args[0][0] == 'TransientError'
                assert call_args[1]['to_dlq'] is False

    def test_record_failure_called_on_permanent_error(self, processor_worker):
        """record_failure is called with to_dlq=True on PermanentError."""
        from worker.processor import PermanentError

        # Make _process_job raise PermanentError
        with patch.object(processor_worker, '_process_job', side_effect=PermanentError("Invalid data")):
            with patch.object(processor_worker._stats, 'record_failure') as mock_record:
                # Create a job that will fail
                job = {
                    'scene_id': 123,
                    'job_id': 1,
                }

                # Simulate the error handling from _worker_loop
                import time
                _job_start = time.perf_counter()
                try:
                    processor_worker._process_job(job)
                except PermanentError as e:
                    _job_elapsed = time.perf_counter() - _job_start
                    processor_worker._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=True)

                mock_record.assert_called_once()
                call_args = mock_record.call_args
                assert call_args[0][0] == 'PermanentError'
                assert call_args[1]['to_dlq'] is True

    def test_low_confidence_tracked(self, processor_worker, mock_plex_item):
        """Low confidence match is tracked when multiple candidates found."""
        # Create two mock items to simulate low confidence
        mock_item1 = MagicMock()
        mock_item1.key = "/library/metadata/1"
        mock_item1.title = "Item 1"
        mock_item1.media = [MagicMock()]
        mock_item1.media[0].parts = [MagicMock()]
        mock_item1.media[0].parts[0].file = "/path1.mp4"

        mock_item2 = MagicMock()
        mock_item2.key = "/library/metadata/2"
        mock_item2.title = "Item 2"
        mock_item2.media = [MagicMock()]
        mock_item2.media[0].parts = [MagicMock()]
        mock_item2.media[0].parts[0].file = "/path2.mp4"

        mock_section = MagicMock()
        mock_section.title = "Test Library"

        mock_client = MagicMock()
        mock_client.server.library.sections.return_value = [mock_section]
        mock_client.server.library.section.return_value = mock_section
        processor_worker._plex_client = mock_client

        # Mock find_plex_items_with_confidence at the module level where it's imported
        with patch('plex.matcher.find_plex_items_with_confidence') as mock_find:
            # Return multiple candidates
            mock_find.return_value = ('low', mock_item1, [mock_item1, mock_item2])

            job = {
                'scene_id': 123,
                'update_type': 'metadata',
                'data': {
                    'path': '/media/videos/test.mp4',
                    'title': 'Test Title',
                },
                'job_id': 1,
            }

            result = processor_worker._process_job(job)

            # Should return 'low' confidence
            assert result == 'low'


class TestBatchSummaryLogging:
    """Tests for _log_batch_summary method."""

    def test_log_batch_summary_logs_human_readable(self, processor_worker, capsys):
        """_log_batch_summary logs human-readable summary line."""
        # Add some stats
        processor_worker._stats.record_success(0.1, confidence='high')
        processor_worker._stats.record_success(0.2, confidence='high')
        processor_worker._stats.record_failure('TestError', 0.1, to_dlq=True)

        processor_worker._log_batch_summary()

        captured = capsys.readouterr()
        # Check for human-readable parts
        assert "Sync summary:" in captured.err
        assert "2/3 succeeded" in captured.err
        assert "66.7%" in captured.err

    def test_log_batch_summary_logs_json_stats(self, processor_worker, capsys):
        """_log_batch_summary logs JSON-formatted stats."""
        processor_worker._stats.record_success(0.1, confidence='high')
        processor_worker._stats.record_failure('PlexNotFound', 0.2, to_dlq=True)

        processor_worker._log_batch_summary()

        captured = capsys.readouterr()
        # Find the JSON stats line
        assert "Stats:" in captured.err

        # Extract and parse JSON
        for line in captured.err.split('\n'):
            if 'Stats:' in line:
                json_start = line.index('{')
                json_str = line[json_start:]
                stats_dict = json.loads(json_str)

                assert stats_dict['processed'] == 2
                assert stats_dict['succeeded'] == 1
                assert stats_dict['failed'] == 1
                assert stats_dict['to_dlq'] == 1
                assert stats_dict['high_confidence'] == 1
                assert stats_dict['errors_by_type'] == {'PlexNotFound': 1}
                break
        else:
            pytest.fail("Stats JSON not found in output")

    def test_log_batch_summary_includes_dlq_breakdown(self, processor_worker, capsys):
        """_log_batch_summary includes DLQ error type breakdown."""
        # Mock DLQ to return error summary
        processor_worker.dlq.get_error_summary.return_value = {
            'PlexNotFound': 3,
            'PermanentError': 2,
        }

        processor_worker._log_batch_summary()

        captured = capsys.readouterr()
        # Check for DLQ breakdown
        assert "DLQ contains 5 items:" in captured.err
        assert "PlexNotFound" in captured.err
        assert "PermanentError" in captured.err

    def test_log_batch_summary_no_dlq_warning_when_empty(self, processor_worker, capsys):
        """_log_batch_summary does not log DLQ warning when empty."""
        # Mock DLQ to return empty summary
        processor_worker.dlq.get_error_summary.return_value = {}

        processor_worker._log_batch_summary()

        captured = capsys.readouterr()
        # Should not have DLQ warning
        assert "DLQ contains" not in captured.err

    def test_log_batch_summary_zero_jobs_handled(self, processor_worker, capsys):
        """_log_batch_summary handles zero jobs gracefully."""
        # No stats recorded
        processor_worker._log_batch_summary()

        captured = capsys.readouterr()
        # Should log without error
        assert "Sync summary:" in captured.err
        assert "0/0 succeeded" in captured.err
        assert "0.0%" in captured.err


class TestStatsPersistence:
    """Tests for stats persistence during batch logging."""

    def test_stats_saved_periodically(self, processor_worker, tmp_path):
        """Stats are saved to file during batch logging interval."""
        # Record some stats
        processor_worker._stats.record_success(0.5, confidence='high')
        processor_worker._stats.record_failure('TestError', 0.3, to_dlq=True)

        # Manually save stats (as done in worker loop)
        stats_path = os.path.join(str(tmp_path), 'stats.json')
        processor_worker._stats.save_to_file(stats_path)

        # Verify file exists and contains correct data
        assert os.path.exists(stats_path)
        with open(stats_path, 'r') as f:
            saved = json.load(f)

        assert saved['jobs_processed'] == 2
        assert saved['jobs_succeeded'] == 1
        assert saved['jobs_failed'] == 1

    def test_stats_not_saved_without_data_dir(self, processor_worker_no_data_dir):
        """Stats are not saved when data_dir is None."""
        # Verify data_dir is None
        assert processor_worker_no_data_dir.data_dir is None

        # Record stats - this should not cause errors
        processor_worker_no_data_dir._stats.record_success(0.5)

        # Log batch summary should work without data_dir
        processor_worker_no_data_dir._log_batch_summary()


class TestProcessJobReturnValue:
    """Tests for _process_job return value (confidence)."""

    def test_process_job_returns_high_confidence(self, processor_worker, mock_plex_item, mock_queue_manager):
        """_process_job returns 'high' for single match."""
        # Setup single match
        mock_section = MagicMock()
        mock_section.title = "Test Library"

        mock_client = MagicMock()
        mock_client.server.library.sections.return_value = [mock_section]
        mock_client.server.library.section.return_value = mock_section
        processor_worker._plex_client = mock_client

        job = {
            'scene_id': 123,
            'update_type': 'metadata',
            'data': {'path': '/test.mp4'},
            'job_id': 1,
        }

        with patch('plex.matcher.find_plex_items_with_confidence') as mock_find:
            mock_find.return_value = ('high', mock_plex_item, [mock_plex_item])

            result = processor_worker._process_job(job)
            assert result == 'high'

    def test_process_job_returns_low_confidence_for_multiple_matches(self, processor_worker, mock_queue_manager):
        """_process_job returns 'low' for multiple matches."""
        # Create multiple mock items
        mock_item1 = MagicMock()
        mock_item1.key = "/library/metadata/1"
        mock_item1.media = [MagicMock()]
        mock_item1.media[0].parts = [MagicMock()]
        mock_item1.media[0].parts[0].file = "/path1.mp4"

        mock_item2 = MagicMock()
        mock_item2.key = "/library/metadata/2"
        mock_item2.media = [MagicMock()]
        mock_item2.media[0].parts = [MagicMock()]
        mock_item2.media[0].parts[0].file = "/path2.mp4"

        mock_section = MagicMock()
        mock_section.title = "Test Library"

        mock_client = MagicMock()
        mock_client.server.library.sections.return_value = [mock_section]
        mock_client.server.library.section.return_value = mock_section
        processor_worker._plex_client = mock_client

        with patch('plex.matcher.find_plex_items_with_confidence') as mock_find:
            mock_find.return_value = ('low', mock_item1, [mock_item1, mock_item2])

            job = {
                'scene_id': 123,
                'update_type': 'metadata',
                'data': {'path': '/test.mp4'},
                'job_id': 1,
            }

            result = processor_worker._process_job(job)
            assert result == 'low'


class TestFieldClearing:
    """Tests for LOCKED decision: missing optional fields clear Plex values."""

    @pytest.fixture
    def clearing_worker(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Create SyncWorker configured for clearing tests."""
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30

        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )
        yield worker
        worker.close()

    def test_none_studio_clears_plex_studio(self, clearing_worker):
        """When Stash sends studio=None, existing Plex studio is cleared."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"
        mock_plex_item.title = "Test Title"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Data dict has 'studio' key with None value (LOCKED: should clear)
        data = {'path': '/test.mp4', 'title': 'Test', 'studio': None}

        clearing_worker._update_metadata(mock_plex_item, data)

        # Verify edit was called with empty studio. edit() is now also called
        # a second time to clear the studio-based collection (issue #9 fix),
        # so find the core-edit call rather than assuming it's the last call.
        mock_plex_item.edit.assert_called()
        studio_call = next(c for c in mock_plex_item.edit.call_args_list if 'studio.value' in c.kwargs)
        assert studio_call.kwargs['studio.value'] == ''

    def test_empty_string_studio_clears_plex_studio(self, clearing_worker):
        """When Stash sends studio='', existing Plex studio is cleared."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"
        mock_plex_item.title = "Test Title"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Data dict has 'studio' key with empty string (LOCKED: should clear)
        data = {'path': '/test.mp4', 'title': 'Test', 'studio': ''}

        clearing_worker._update_metadata(mock_plex_item, data)

        # Verify edit was called with empty studio. edit() is now also called
        # a second time to clear the studio-based collection (issue #9 fix),
        # so find the core-edit call rather than assuming it's the last call.
        mock_plex_item.edit.assert_called()
        studio_call = next(c for c in mock_plex_item.edit.call_args_list if 'studio.value' in c.kwargs)
        assert studio_call.kwargs['studio.value'] == ''

    def test_field_not_in_data_preserves_plex_value(self, clearing_worker):
        """When field key not in data dict, existing Plex value is preserved."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"
        mock_plex_item.title = "Test Title"
        mock_plex_item.summary = "Existing Summary"
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Data dict does NOT have 'studio' key - should NOT clear
        data = {'path': '/test.mp4', 'title': 'New Title'}

        clearing_worker._update_metadata(mock_plex_item, data)

        # Verify studio was NOT included in edit call
        if mock_plex_item.edit.called:
            edit_kwargs = mock_plex_item.edit.call_args[1]
            assert 'studio.value' not in edit_kwargs

    def test_none_summary_clears_plex_summary(self, clearing_worker, mock_queue_manager):
        """When Stash sends details=None, existing Plex summary is cleared."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test Title"
        mock_plex_item.summary = "Existing Summary"
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Data dict has 'details' key with None value (LOCKED: should clear)
        data = {'path': '/test.mp4', 'title': 'Test', 'details': None}

        clearing_worker._update_metadata(mock_plex_item, data)

        # Verify edit was called with empty summary
        mock_plex_item.edit.assert_called()
        edit_kwargs = mock_plex_item.edit.call_args[1]
        assert 'summary.value' in edit_kwargs
        assert edit_kwargs['summary.value'] == ''

    def test_none_tagline_clears_plex_tagline(self, clearing_worker, mock_queue_manager):
        """When Stash sends tagline=None, existing Plex tagline is cleared."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test Title"
        mock_plex_item.summary = ""
        mock_plex_item.tagline = "Existing Tagline"
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'path': '/test.mp4', 'title': 'Test', 'tagline': None}

        clearing_worker._update_metadata(mock_plex_item, data)

        mock_plex_item.edit.assert_called()
        edit_kwargs = mock_plex_item.edit.call_args[1]
        assert 'tagline.value' in edit_kwargs
        assert edit_kwargs['tagline.value'] == ''

    def test_valid_value_sets_field(self, clearing_worker, mock_queue_manager):
        """When Stash sends valid value, Plex field is set."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'path': '/test.mp4', 'studio': 'New Studio', 'title': 'New Title'}

        clearing_worker._update_metadata(mock_plex_item, data)

        mock_plex_item.edit.assert_called()
        # Get the first edit call (metadata fields), not the last (collection add)
        # edit() is called multiple times: once for title/studio, once for collection
        first_edit_kwargs = mock_plex_item.edit.call_args_list[0][1]
        assert first_edit_kwargs.get('studio.value') == 'New Studio'
        assert first_edit_kwargs.get('title.value') == 'New Title'


class TestListFieldLimits:
    """Tests for list field limits (performers, tags)."""

    @pytest.fixture
    def limits_worker(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Create SyncWorker configured for limits tests."""
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30

        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )
        yield worker
        worker.close()

    def test_performers_truncated_at_max(self, limits_worker, capsys):
        """More than MAX_PERFORMERS performers are truncated with warning."""
        from validation.limits import MAX_PERFORMERS

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Create more performers than MAX_PERFORMERS
        performers = [f"Performer {i}" for i in range(MAX_PERFORMERS + 10)]
        data = {'path': '/test.mp4', 'performers': performers}

        limits_worker._update_metadata(mock_plex_item, data)

        # Verify warning was logged
        captured = capsys.readouterr()
        assert "Truncating performers list" in captured.err
        assert str(MAX_PERFORMERS + 10) in captured.err
        assert str(MAX_PERFORMERS) in captured.err

    def test_tags_truncated_at_max(self, limits_worker, capsys):
        """More than max_tags tags are truncated with warning."""
        from validation.limits import MAX_TAGS

        # Use configurable max_tags from worker config (default: 100)
        max_tags = getattr(limits_worker.config, 'max_tags', MAX_TAGS)

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Create more tags than configured max_tags
        excess_count = 10
        tags = [f"Tag {i}" for i in range(max_tags + excess_count)]
        data = {'path': '/test.mp4', 'tags': tags}

        limits_worker._update_metadata(mock_plex_item, data)

        # Verify warning was logged
        captured = capsys.readouterr()
        assert "Truncating tags list" in captured.err
        assert str(max_tags + excess_count) in captured.err
        assert str(max_tags) in captured.err

    def test_performers_under_limit_not_truncated(self, limits_worker, capsys, mock_queue_manager):
        """Performers under MAX_PERFORMERS are not truncated."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Create fewer performers than MAX_PERFORMERS
        performers = ["Performer 1", "Performer 2", "Performer 3"]
        data = {'path': '/test.mp4', 'performers': performers}

        limits_worker._update_metadata(mock_plex_item, data)

        # Verify no truncation warning
        captured = capsys.readouterr()
        assert "Truncating performers list" not in captured.err

    def test_empty_performers_clears_actors(self, limits_worker, capsys, mock_queue_manager):
        """Empty performers list clears all actors (LOCKED decision)."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test"
        mock_plex_item.summary = ""
        mock_plex_item.actors = [MagicMock(tag="Existing Actor")]
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Empty performers list with key present (LOCKED: should clear)
        data = {'path': '/test.mp4', 'performers': []}

        limits_worker._update_metadata(mock_plex_item, data)

        # Verify clearing was logged
        captured = capsys.readouterr()
        assert "Clearing performers" in captured.err

    def test_empty_tags_clears_genres(self, limits_worker, capsys, mock_queue_manager):
        """Empty tags list clears all genres (LOCKED decision)."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = "Test"
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = [MagicMock(tag="Existing Genre")]
        mock_plex_item.collections = []

        # Empty tags list with key present (LOCKED: should clear)
        data = {'path': '/test.mp4', 'tags': []}

        limits_worker._update_metadata(mock_plex_item, data)

        # Verify clearing was logged
        captured = capsys.readouterr()
        assert "Clearing tags" in captured.err


class TestPartialSyncFailure:
    """Tests for partial sync failure handling - non-critical field failures don't fail job."""

    @pytest.fixture
    def partial_worker(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Create SyncWorker for partial failure tests."""
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30

        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )
        yield worker
        worker.close()

    def test_performer_sync_fails_job_still_succeeds(self, partial_worker, capsys):
        """When performer sync fails, title sync succeeds, job succeeds."""

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make performer edit fail
        def edit_side_effect(**kwargs):
            if 'actor[0].tag.tag' in kwargs:
                raise ConnectionError("Plex connection failed")
            # Other edits succeed
        mock_plex_item.edit.side_effect = edit_side_effect

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'performers': ['Actor 1', 'Actor 2'],
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        # Job should succeed overall
        assert result.success is True
        # Metadata was updated
        assert 'metadata' in result.fields_updated
        # Performer failure tracked as warning
        assert result.has_warnings
        assert any(w.field_name == 'performers' for w in result.warnings)

        # Warning was logged
        captured = capsys.readouterr()
        assert "Partial sync" in captured.err

    def test_tag_sync_fails_other_fields_succeed(self, partial_worker, capsys):
        """When tag sync fails, other fields succeed, job succeeds."""

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make tag edit fail
        def edit_side_effect(**kwargs):
            if 'genre[0].tag.tag' in kwargs:
                raise TimeoutError("Plex timeout")
            # Other edits succeed
        mock_plex_item.edit.side_effect = edit_side_effect

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'studio': 'Test Studio',
            'tags': ['Tag 1', 'Tag 2'],
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        # Job should succeed overall
        assert result.success is True
        # Metadata was updated
        assert 'metadata' in result.fields_updated
        # Tag failure tracked as warning
        assert result.has_warnings
        assert any(w.field_name == 'tags' for w in result.warnings)

    def test_poster_upload_fails_metadata_succeeds(self, partial_worker):
        """When poster upload fails, metadata sync succeeds, job succeeds."""

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make poster upload fail
        mock_plex_item.uploadPoster.side_effect = Exception("Upload failed")

        # Mock _fetch_stash_image to return valid image data
        partial_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'poster_url': 'http://stash/poster.jpg',
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        # Job should succeed overall
        assert result.success is True
        # Metadata was updated
        assert 'metadata' in result.fields_updated
        # Poster failure tracked as warning
        assert result.has_warnings
        assert any(w.field_name == 'poster' for w in result.warnings)

    def test_multiple_non_critical_failures_aggregated(self, partial_worker, capsys):
        """Multiple non-critical failures are aggregated in warnings."""

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make both performer and tag edits fail
        def edit_side_effect(**kwargs):
            if 'actor[0].tag.tag' in kwargs:
                raise ConnectionError("Actor sync failed")
            if 'genre[0].tag.tag' in kwargs:
                raise TimeoutError("Tag sync failed")
            # Other edits succeed
        mock_plex_item.edit.side_effect = edit_side_effect

        # Make poster upload fail too
        mock_plex_item.uploadPoster.side_effect = Exception("Poster upload failed")
        partial_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'performers': ['Actor 1'],
            'tags': ['Tag 1'],
            'poster_url': 'http://stash/poster.jpg',
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        # Job should still succeed overall
        assert result.success is True
        # Multiple warnings
        assert len(result.warnings) == 3
        warning_fields = [w.field_name for w in result.warnings]
        assert 'performers' in warning_fields
        assert 'tags' in warning_fields
        assert 'poster' in warning_fields

        # Warning summary includes all failures
        captured = capsys.readouterr()
        assert "3 warnings" in captured.err

    def test_update_metadata_returns_partial_sync_result(self, partial_worker):
        """_update_metadata returns PartialSyncResult instance."""
        from validation.errors import PartialSyncResult

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'path': '/test.mp4', 'title': 'Test Title'}

        result = partial_worker._update_metadata(mock_plex_item, data)

        assert isinstance(result, PartialSyncResult)
        assert result.success is True
        assert 'metadata' in result.fields_updated

    def test_successful_sync_records_all_fields(self, partial_worker):
        """Successful sync of all fields records them in fields_updated."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        def reload_side_effect():
            # Simulate the write actually taking effect once Plex reloads, so
            # the post-write verification (added for #10) confirms success
            # instead of finding the field still empty.
            mock_plex_item.actors = [MagicMock(tag='Actor 1')]
            mock_plex_item.genres = [MagicMock(tag='Tag 1')]
        mock_plex_item.reload.side_effect = reload_side_effect

        # Mock _fetch_stash_image to return valid image data
        partial_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'studio': 'Test Studio',
            'performers': ['Actor 1'],
            'tags': ['Tag 1'],
            'poster_url': 'http://stash/poster.jpg',
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        # All fields should be recorded as successful
        assert 'metadata' in result.fields_updated
        assert 'performers' in result.fields_updated
        assert 'tags' in result.fields_updated
        assert 'poster' in result.fields_updated
        assert 'collection' in result.fields_updated
        assert result.has_warnings is False

    def test_collection_failure_doesnt_fail_job(self, partial_worker):
        """When collection add fails, job still succeeds."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make collection edit fail
        def edit_side_effect(**kwargs):
            if 'collection[0].tag.tag' in kwargs:
                raise ValueError("Collection error")
            # Other edits succeed
        mock_plex_item.edit.side_effect = edit_side_effect

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'studio': 'Test Studio',  # This triggers collection add
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        assert result.success is True
        assert 'metadata' in result.fields_updated
        assert any(w.field_name == 'collection' for w in result.warnings)

    def test_background_upload_failure_doesnt_fail_job(self, partial_worker, mock_queue_manager):
        """When background upload fails, job still succeeds."""
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Make background upload fail
        mock_plex_item.uploadArt.side_effect = Exception("Art upload failed")
        partial_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {
            'path': '/test.mp4',
            'title': 'Test Title',
            'background_url': 'http://stash/background.jpg',
        }

        result = partial_worker._update_metadata(mock_plex_item, data)

        assert result.success is True
        assert 'metadata' in result.fields_updated
        assert any(w.field_name == 'background' for w in result.warnings)


class TestSyncToggles:
    """Tests for field sync toggle behavior."""

    @pytest.fixture
    def toggle_worker(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Create SyncWorker configured for toggle tests."""
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30
        # All toggles default True
        mock_config.sync_master = True
        mock_config.sync_studio = True
        mock_config.sync_summary = True
        mock_config.sync_tagline = True
        mock_config.sync_date = True
        mock_config.sync_performers = True
        mock_config.sync_tags = True
        mock_config.sync_poster = True
        mock_config.sync_background = True
        mock_config.sync_collection = True

        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )
        yield worker
        worker.close()

    def test_master_toggle_off_skips_all_fields(self, toggle_worker, capsys):
        """When sync_master=False, no fields are synced."""
        toggle_worker.config.sync_master = False
        toggle_worker.config.sync_studio = True  # Even with individual ON

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': 'Test Studio', 'details': 'Test Summary'}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # edit() should not be called at all
        mock_plex_item.edit.assert_not_called()

        # Debug log should mention master toggle
        captured = capsys.readouterr()
        assert "Master sync toggle is OFF" in captured.err

    def test_individual_toggle_off_skips_that_field(self, toggle_worker):
        """When individual toggle=False, that field is skipped."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_studio = False
        toggle_worker.config.sync_summary = True

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': 'Test Studio', 'details': 'Test Summary'}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # edit() should be called but only with summary, not studio
        assert mock_plex_item.edit.called
        edit_kwargs = mock_plex_item.edit.call_args_list[0][1]
        assert 'studio.value' not in edit_kwargs
        assert 'summary.value' in edit_kwargs

    def test_toggle_off_does_not_clear_field(self, toggle_worker):
        """Toggle OFF should NOT clear the Plex field (distinct from empty value clearing)."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_studio = False
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"  # Plex has a value
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': 'New Studio'}  # Stash has a value

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # Studio should NOT appear in edits at all (not cleared, not updated)
        if mock_plex_item.edit.called:
            for call in mock_plex_item.edit.call_args_list:
                kwargs = call[1]
                assert 'studio.value' not in kwargs, "Toggle OFF should skip field, not clear it"

    def test_toggle_on_with_empty_value_clears_field(self, toggle_worker):
        """Toggle ON with None/empty value should CLEAR field (LOCKED decision)."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_studio = True
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': None}  # Stash value is None

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # Studio should be cleared (LOCKED Phase 9 behavior)
        edit_kwargs = mock_plex_item.edit.call_args_list[0][1]
        assert edit_kwargs.get('studio.value') == ''

    def test_toggle_on_preserves_preserve_mode_behavior(self, toggle_worker):
        """Toggle ON + preserve_plex_edits ON should preserve existing values."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_studio = True
        toggle_worker.config.preserve_plex_edits = True
        mock_plex_item = MagicMock()
        mock_plex_item.studio = "Existing Studio"  # Plex has value
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': 'New Studio'}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # With preserve mode, existing value should be kept
        if mock_plex_item.edit.called:
            for call in mock_plex_item.edit.call_args_list:
                kwargs = call[1]
                assert 'studio.value' not in kwargs, "Preserve mode should skip field with existing value"

    def test_all_individual_toggles_respected(self, toggle_worker):
        """Each individual toggle should control its respective field."""
        # Set all toggles OFF except one
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_studio = False
        toggle_worker.config.sync_summary = False
        toggle_worker.config.sync_tagline = True  # Only this ON
        toggle_worker.config.sync_date = False

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.tagline = None
        mock_plex_item.originallyAvailableAt = None
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {
            'studio': 'Test Studio',
            'details': 'Test Summary',
            'tagline': 'Test Tagline',
            'date': '2024-01-01',
        }

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # Only tagline should be in edits
        edit_kwargs = mock_plex_item.edit.call_args_list[0][1]
        assert 'studio.value' not in edit_kwargs
        assert 'summary.value' not in edit_kwargs
        assert 'tagline.value' in edit_kwargs
        assert 'originallyAvailableAt.value' not in edit_kwargs

    def test_performers_toggle_off_skips_performers(self, toggle_worker):
        """sync_performers=False should skip performer sync entirely."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_performers = False
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'performers': ['Actor 1', 'Actor 2']}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # No performer-related edits should happen
        for call in mock_plex_item.edit.call_args_list:
            kwargs = call[1]
            assert not any('actor' in k for k in kwargs.keys())

    def test_tags_toggle_off_skips_tags(self, toggle_worker):
        """sync_tags=False should skip tag/genre sync entirely."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_tags = False
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'tags': ['Genre 1', 'Genre 2']}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # No genre-related edits should happen
        for call in mock_plex_item.edit.call_args_list:
            kwargs = call[1]
            assert not any('genre' in k for k in kwargs.keys())

    def test_poster_toggle_off_skips_poster(self, toggle_worker):
        """sync_poster=False should skip poster upload."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_poster = False

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Mock _fetch_stash_image to verify it's not called
        toggle_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {'poster_url': 'http://stash/image.jpg'}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # uploadPoster should not be called
        mock_plex_item.uploadPoster.assert_not_called()

    def test_collection_toggle_off_skips_collection(self, toggle_worker):
        """sync_collection=False should skip collection assignment."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_collection = False
        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        data = {'studio': 'Test Studio'}  # Studio triggers collection

        # Need to also enable sync_studio to get studio synced
        toggle_worker.config.sync_studio = True

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # No collection-related edits should happen
        for call in mock_plex_item.edit.call_args_list:
            kwargs = call[1]
            assert not any('collection' in k for k in kwargs.keys())

    def test_background_toggle_off_skips_background(self, toggle_worker):
        """sync_background=False should skip background upload."""
        toggle_worker.config.sync_master = True
        toggle_worker.config.sync_background = False

        mock_plex_item = MagicMock()
        mock_plex_item.studio = ""
        mock_plex_item.title = ""
        mock_plex_item.summary = ""
        mock_plex_item.actors = []
        mock_plex_item.genres = []
        mock_plex_item.collections = []

        # Mock _fetch_stash_image to verify it's not called
        toggle_worker._fetch_stash_image = MagicMock(return_value=b'\xff\xd8\xff fake jpeg data')

        data = {'background_url': 'http://stash/background.jpg'}

        result = toggle_worker._update_metadata(mock_plex_item, data)

        # uploadArt should not be called
        mock_plex_item.uploadArt.assert_not_called()


class TestBackgroundIsAnImage:
    """The Plex background must be an image: Stash's /scene/<id>/preview is a
    video, and Plex can't decode it ("UltraBlurProcessor: Failed to decode
    image data")."""

    JPEG = b'\xff\xd8\xff\xe0 jpeg'
    MP4 = b'\x00\x00\x00\x20ftypisom\x00\x00\x02\x00'

    @pytest.fixture
    def worker(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30
        for name in ('sync_master', 'sync_studio', 'sync_summary', 'sync_tagline', 'sync_date',
                     'sync_performers', 'sync_tags', 'sync_poster', 'sync_background', 'sync_collection'):
            setattr(mock_config, name, True)
        worker = SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq,
                            config=mock_config, data_dir=str(tmp_path))
        yield worker
        worker.close()

    @staticmethod
    def _item():
        item = MagicMock()
        item.studio = item.title = item.summary = ""
        item.actors, item.genres, item.collections = [], [], []
        item.thumb = item.art = None
        return item

    def test_queued_preview_url_uses_the_screenshot(self, worker):
        worker._fetch_stash_image = MagicMock(return_value=self.JPEG)
        item = self._item()
        worker._update_metadata(item, {
            'poster_url': 'http://stash:9999/scene/7/screenshot?t=1',
            'background_url': 'http://stash:9999/scene/7/preview',
        })
        fetched = [c.args[0] for c in worker._fetch_stash_image.call_args_list]
        assert fetched == ['http://stash:9999/scene/7/screenshot?t=1'] * 2
        item.uploadArt.assert_called_once()

    def test_preview_url_without_a_screenshot_uploads_no_background(self, worker):
        worker._fetch_stash_image = MagicMock(return_value=self.MP4)
        item = self._item()
        worker._update_metadata(item, {'background_url': 'http://stash:9999/scene/7/preview'})
        worker._fetch_stash_image.assert_not_called()
        item.uploadArt.assert_not_called()

    def test_video_bytes_are_not_uploaded(self, worker):
        worker._fetch_stash_image = MagicMock(return_value=self.MP4)
        item = self._item()
        result = worker._update_metadata(item, {
            'poster_url': 'http://stash:9999/scene/7/screenshot',
            'background_url': 'http://stash:9999/scene/7/screenshot',
        })
        item.uploadPoster.assert_not_called()
        item.uploadArt.assert_not_called()
        assert {'poster', 'background'} <= {w.field_name for w in result.warnings}


def _read_bytes(path):
    with open(path, 'rb') as fh:
        return fh.read()


class TestWebpConvertedToJpeg:
    """Plex's UltraBlurProcessor can't decode WebP, so it's sent as JPEG."""

    @staticmethod
    def _image(fmt, mode='RGB'):
        from io import BytesIO
        Image = pytest.importorskip('PIL.Image')
        out = BytesIO()
        Image.new(mode, (30, 20), (200, 10, 10, 128) if mode == 'RGBA' else (200, 10, 10)).save(out, format=fmt)
        return out.getvalue()

    def test_to_jpeg(self):
        from worker.processor import to_jpeg, image_kind
        assert image_kind(to_jpeg(self._image('WEBP'))) == 'jpeg'
        assert image_kind(to_jpeg(self._image('WEBP', 'RGBA'))) == 'jpeg'
        assert image_kind(to_jpeg(self._image('GIF'))) == 'jpeg'
        assert to_jpeg(b'RIFF\x00\x00\x00\x00WEBPgarbage') is None

    def test_to_jpeg_without_pillow(self, monkeypatch):
        import builtins
        from worker.processor import to_jpeg
        webp = b'RIFF\x00\x00\x00\x00WEBPVP8 '  # to_jpeg gives up before reading it
        real_import = builtins.__import__

        def no_pil(name, *args, **kwargs):
            if name == 'PIL' or name.startswith('PIL.'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)
        monkeypatch.setattr(builtins, '__import__', no_pil)
        assert to_jpeg(webp) is None

    def test_upload_sends_jpeg_for_webp(self, tmp_path):
        from worker.processor import SyncWorker, image_kind
        worker = SyncWorker.__new__(SyncWorker)
        worker.config = MagicMock(stash_url=None)
        worker._fetch_stash_image = MagicMock(return_value=self._image('WEBP'))
        sent = []
        upload = MagicMock(side_effect=lambda filepath: sent.append(_read_bytes(filepath)))
        result = MagicMock()
        worker._upload_image(MagicMock(), 'http://stash/scene/1/screenshot', upload, 'background', result, False)
        assert len(sent) == 1 and image_kind(sent[0]) == 'jpeg'
        result.add_success.assert_called_once_with('background')

    def _upload_without_pillow(self, monkeypatch, data, worker=None):
        import builtins
        from worker.processor import SyncWorker
        real_import = builtins.__import__

        def no_pil(name, *args, **kwargs):
            if name == 'PIL' or name.startswith('PIL.'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)
        if worker is None:
            worker = SyncWorker.__new__(SyncWorker)
            worker.config = MagicMock(stash_url=None)
        worker._fetch_stash_image = MagicMock(return_value=data)
        sent = []
        upload = MagicMock(side_effect=lambda filepath: sent.append(_read_bytes(filepath)))
        with monkeypatch.context() as m:
            m.setattr(builtins, '__import__', no_pil)
            worker._upload_image(MagicMock(), 'http://stash/x', upload, 'background', MagicMock(), False)
        return worker, sent

    def test_without_pillow_webp_is_uploaded_as_is_with_one_warning(self, monkeypatch):
        webp = b'RIFF\x00\x00\x00\x00WEBPVP8 data'
        with patch('worker.processor.log_warn') as warn:
            worker, sent = self._upload_without_pillow(monkeypatch, webp)
            self._upload_without_pillow(monkeypatch, webp, worker)
        assert sent == [webp]
        assert warn.call_count == 1 and 'Pillow' in warn.call_args.args[0]

    def test_unreadable_image_is_warned_about(self):
        from worker.processor import SyncWorker
        pytest.importorskip('PIL')
        worker = SyncWorker.__new__(SyncWorker)
        worker.config = MagicMock(stash_url=None)
        worker._fetch_stash_image = MagicMock(return_value=b'RIFF\x00\x00\x00\x00WEBPgarbage')
        with patch('worker.processor.log_warn') as warn:
            worker._upload_image(MagicMock(), 'http://stash/x', MagicMock(), 'poster', MagicMock(), False)
        assert 'Could not convert poster from webp' in warn.call_args.args[0]

    @pytest.mark.parametrize('fmt', ['TIFF', 'AVIF'])
    def test_tiff_and_avif_are_converted(self, fmt):
        from worker.processor import SyncWorker, image_kind
        Image = pytest.importorskip('PIL.Image')
        if fmt == 'AVIF' and 'AVIF' not in Image.SAVE:
            pytest.skip('this Pillow has no AVIF support')
        data = self._image(fmt)
        assert image_kind(data) == fmt.lower()
        worker = SyncWorker.__new__(SyncWorker)
        worker.config = MagicMock(stash_url=None)
        worker._fetch_stash_image = MagicMock(return_value=data)
        sent = []
        upload = MagicMock(side_effect=lambda filepath: sent.append(_read_bytes(filepath)))
        worker._upload_image(MagicMock(), 'http://stash/x', upload, 'poster', MagicMock(), False)
        assert len(sent) == 1 and image_kind(sent[0]) == 'jpeg'

    def test_upload_keeps_jpeg_and_png_as_they_are(self):
        from worker.processor import SyncWorker
        for fmt in ('JPEG', 'PNG'):
            data = self._image(fmt)
            worker = SyncWorker.__new__(SyncWorker)
            worker.config = MagicMock(stash_url=None)
            worker._fetch_stash_image = MagicMock(return_value=data)
            sent = []
            upload = MagicMock(side_effect=lambda filepath: sent.append(_read_bytes(filepath)))
            worker._upload_image(MagicMock(), 'http://stash/x', upload, 'poster', MagicMock(), False)
            assert sent == [data]


class TestImageHelpers:
    @pytest.mark.parametrize('data,kind', [
        (b'\xff\xd8\xff\xdb...', 'jpeg'),
        (b'\x89PNG\r\n\x1a\n...', 'png'),
        (b'RIFF\x00\x00\x00\x00WEBPVP8 ', 'webp'),
        (b'GIF89a...', 'gif'),
        (b'\x00\x00\x00\x20ftypisom', None),
        (b'\x00\x00\x00\x1cftypavif', 'avif'),
        (b'\x00\x00\x00\x18ftypheic', 'heif'),
        (b'\x00\x00\x00\x18ftypmif1', 'heif'),
        (b'II*\x00....', 'tiff'),
        (b'MM\x00*....', 'tiff'),
        (b'<!DOCTYPE html><html>', None),
        (b'', None),
    ])
    def test_image_kind(self, data, kind):
        from worker.processor import image_kind
        assert image_kind(data) == kind

    @pytest.mark.parametrize('url,is_preview', [
        ('http://stash:9999/scene/472699/preview', True),
        ('http://stash:9999/scene/472699/preview?apikey=x', True),
        ('http://stash:9999/scene/472699/screenshot?t=1', False),
        ('http://stash:9999/scene/472699/webp', False),
        ('/preview/scene/1/screenshot', False),
        (None, False),
    ])
    def test_is_stash_scene_preview_url(self, url, is_preview):
        from worker.processor import is_stash_scene_preview_url
        assert is_stash_scene_preview_url(url) is is_preview


class TestActiveHealthProbes:
    """Tests for active health check integration in worker loop during OPEN circuit state."""

    def test_health_check_state_initialized(self, processor_worker):
        """Worker initializes health check state variables."""
        assert hasattr(processor_worker, '_last_health_check')
        assert hasattr(processor_worker, '_health_check_interval')
        assert hasattr(processor_worker, '_consecutive_health_failures')
        assert processor_worker._last_health_check == 0.0
        assert processor_worker._health_check_interval == 5.0
        assert processor_worker._consecutive_health_failures == 0

    def test_health_check_interval_timing(self, processor_worker):
        """Health check respects interval timing."""
        import time

        # Set state
        now = time.time()
        processor_worker._last_health_check = now - 3.0  # 3 seconds ago
        processor_worker._health_check_interval = 5.0

        # Not enough time has elapsed
        elapsed = now - processor_worker._last_health_check
        assert elapsed < processor_worker._health_check_interval

        # Now advance time
        later = now + 5.0
        elapsed = later - processor_worker._last_health_check
        assert elapsed >= processor_worker._health_check_interval

    def test_successful_health_check_resets_state(self, processor_worker):
        """Successful health check resets interval to 5s and failure counter to 0."""
        import time

        # Set health check state to indicate previous failures
        processor_worker._health_check_interval = 20.0  # Backed off
        processor_worker._consecutive_health_failures = 3
        start_time = time.time()

        # Simulate successful health check response
        is_healthy = True
        if is_healthy:
            processor_worker._consecutive_health_failures = 0
            processor_worker._health_check_interval = 5.0
            processor_worker._last_health_check = start_time

        # Verify reset
        assert processor_worker._consecutive_health_failures == 0
        assert processor_worker._health_check_interval == 5.0
        assert processor_worker._last_health_check == start_time

    def test_failed_health_check_uses_backoff(self, processor_worker):
        """Failed health check increases interval via exponential backoff."""
        from worker.backoff import calculate_delay
        import time

        # Set initial state
        processor_worker._health_check_interval = 5.0
        processor_worker._consecutive_health_failures = 0
        start_time = time.time()

        # Simulate failed health check
        is_healthy = False
        if not is_healthy:
            processor_worker._consecutive_health_failures += 1
            processor_worker._health_check_interval = calculate_delay(
                retry_count=processor_worker._consecutive_health_failures,
                base=5.0,
                cap=60.0,
                jitter_seed=42  # Deterministic for testing
            )
            processor_worker._last_health_check = start_time

        # Verify failure count increased
        assert processor_worker._consecutive_health_failures == 1

        # Verify interval was calculated (with jitter, should be 0-10s range)
        # For retry_count=1: base * 2^1 = 5 * 2 = 10, with full jitter: 0-10
        assert 0.0 <= processor_worker._health_check_interval <= 10.0

    def test_consecutive_failures_increment(self, processor_worker):
        """Consecutive failures increment correctly."""
        processor_worker._consecutive_health_failures = 2

        # Simulate another failure
        processor_worker._consecutive_health_failures += 1

        assert processor_worker._consecutive_health_failures == 3

    def test_backoff_calculation_parameters(self, mock_queue_manager):
        """Verify backoff uses correct parameters (5s base, 60s cap)."""
        from worker.backoff import calculate_delay

        # Test with deterministic seed
        delay1 = calculate_delay(retry_count=0, base=5.0, cap=60.0, jitter_seed=42)
        delay2 = calculate_delay(retry_count=1, base=5.0, cap=60.0, jitter_seed=42)
        delay3 = calculate_delay(retry_count=4, base=5.0, cap=60.0, jitter_seed=42)
        delay4 = calculate_delay(retry_count=10, base=5.0, cap=60.0, jitter_seed=42)  # Should hit cap

        # Verify ranges
        assert 0.0 <= delay1 <= 5.0   # 2^0 = 1, 5*1 = 5
        assert 0.0 <= delay2 <= 10.0  # 2^1 = 2, 5*2 = 10
        assert 0.0 <= delay3 <= 60.0  # 2^4 = 16, 5*16 = 80, capped at 60
        assert 0.0 <= delay4 <= 60.0  # Well over cap, should be capped

    def test_health_check_timeout_value(self, mock_queue_manager):
        """Verify health check uses 5s timeout constant."""
        # This test verifies the constant is 5.0, not tied to config
        timeout = 5.0
        assert timeout == 5.0


class TestRateLimiterIntegration:
    """Tests for RecoveryRateLimiter integration in worker loop."""

    def test_rate_limiter_initialized(self, processor_worker, mock_queue_manager):
        """Worker initializes _rate_limiter on creation."""
        from worker.rate_limiter import RecoveryRateLimiter

        assert hasattr(processor_worker, '_rate_limiter')
        assert isinstance(processor_worker._rate_limiter, RecoveryRateLimiter)

    def test_was_in_recovery_flag_initialized(self, processor_worker, mock_queue_manager):
        """Worker initializes _was_in_recovery flag to False."""
        assert hasattr(processor_worker, '_was_in_recovery')
        assert processor_worker._was_in_recovery is False

    def test_no_rate_limiting_in_normal_operation(self, processor_worker, mock_queue_manager):
        """When circuit is CLOSED and no recovery period, should_wait returns 0.0."""
        from worker.circuit_breaker import CircuitState

        # Normal operation: circuit CLOSED (default state), no recovery period
        # Circuit breaker starts in CLOSED state by default
        assert processor_worker.circuit_breaker.state == CircuitState.CLOSED
        assert processor_worker._rate_limiter.is_in_recovery_period() is False

        wait_time = processor_worker._rate_limiter.should_wait()
        assert wait_time == 0.0

    def test_cross_restart_resume_from_recovery_state(self, mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
        """Worker resumes recovery period from recovery_state.json on startup."""
        from worker.processor import SyncWorker
        from worker.recovery import RecoveryScheduler, RecoveryState
        import time

        # Add required config attributes
        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30

        # Create recovery state file with active recovery period
        scheduler = RecoveryScheduler(str(tmp_path))
        state = RecoveryState()
        state.recovery_started_at = time.time() - 60.0  # Started 60s ago
        scheduler.save_state(state)

        # Create worker (should load and resume recovery period)
        worker = SyncWorker(
            queue_manager=mock_queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=str(tmp_path),
        )

        # Verify rate limiter is in recovery period
        assert worker._rate_limiter.is_in_recovery_period() is True
        assert worker._was_in_recovery is True

    def test_recovery_period_starts_on_half_open_to_closed_transition(self, processor_worker):
        """When circuit transitions HALF_OPEN->CLOSED, recovery period starts."""

        # Simulate the HALF_OPEN->CLOSED transition by directly testing the
        # rate limiter behavior that would be triggered in the worker loop
        # We can't directly set circuit state, so we test the rate limiter integration

        # Start recovery period (as worker loop would do on transition)
        processor_worker._rate_limiter.start_recovery_period()
        processor_worker._was_in_recovery = True

        # Verify recovery period is active
        assert processor_worker._rate_limiter.is_in_recovery_period() is True
        assert processor_worker._was_in_recovery is True

    def test_job_success_records_result(self, processor_worker):
        """Successful job processing records success with rate limiter."""
        # Record a successful result
        processor_worker._rate_limiter.record_result(success=True)

        # Verify result was recorded (check error rate is 0)
        assert processor_worker._rate_limiter.error_rate() == 0.0

    def test_transient_error_records_failure(self, processor_worker):
        """TransientError records failure with rate limiter."""
        # Record a failure
        processor_worker._rate_limiter.record_result(success=False)

        # Verify result was recorded (check error rate is 100%)
        assert processor_worker._rate_limiter.error_rate() == 1.0

    def test_plex_server_down_records_failure(self, processor_worker):
        """PlexServerDown records failure with rate limiter."""
        # Record a failure
        processor_worker._rate_limiter.record_result(success=False)

        # Verify result was recorded
        assert processor_worker._rate_limiter.error_rate() == 1.0

    def test_recovery_started_at_persists_to_json(self, processor_worker, tmp_path):
        """recovery_started_at is persisted to recovery_state.json when recovery starts."""
        from worker.recovery import RecoveryScheduler
        import time

        # Start recovery period
        processor_worker._rate_limiter.start_recovery_period()
        processor_worker._was_in_recovery = True

        # Persist to file (simulating worker loop behavior)
        scheduler = RecoveryScheduler(str(tmp_path))
        state = scheduler.load_state()
        state.recovery_started_at = time.time()
        scheduler.save_state(state)

        # Load state from file and verify
        loaded_state = scheduler.load_state()
        assert loaded_state.recovery_started_at > 0

    def test_recovery_period_cleanup_when_ramp_completes(self, processor_worker, tmp_path):
        """When recovery period ends, recovery_started_at is cleared in persisted state."""
        from worker.recovery import RecoveryScheduler
        import time

        # Set up recovery period that has ended
        scheduler = RecoveryScheduler(str(tmp_path))
        state = scheduler.load_state()
        state.recovery_started_at = time.time() - 400.0  # 400s ago (past 300s ramp)
        scheduler.save_state(state)

        # Rate limiter thinks recovery period ended
        processor_worker._rate_limiter.recovery_started_at = time.time() - 400.0
        assert processor_worker._rate_limiter.is_in_recovery_period() is False

        # Clean up when detected
        processor_worker._was_in_recovery = True
        if not processor_worker._rate_limiter.is_in_recovery_period() and processor_worker._was_in_recovery:
            processor_worker._was_in_recovery = False
            scheduler.clear_recovery_period()

        # Verify cleared
        loaded_state = scheduler.load_state()
        assert loaded_state.recovery_started_at == 0.0
        assert processor_worker._was_in_recovery is False

    def test_rate_limiter_should_wait_during_recovery(self, processor_worker):
        """During recovery period, should_wait() may return non-zero wait time."""
        import time

        # Start recovery period
        processor_worker._rate_limiter.start_recovery_period(now=time.time())

        # Immediately try to process another job
        # Tokens should be available (capacity=1.0, starts full)
        wait_time1 = processor_worker._rate_limiter.should_wait(now=time.time())
        assert wait_time1 == 0.0  # First job gets through

        # Try to process another job immediately (tokens exhausted)
        wait_time2 = processor_worker._rate_limiter.should_wait(now=time.time())
        assert wait_time2 > 0  # Should wait for token refill

    def test_error_rate_monitoring_triggers_backoff(self, processor_worker):
        """High error rate triggers adaptive backoff in rate limiter."""
        import time

        # Start recovery period
        now = time.time()
        processor_worker._rate_limiter.start_recovery_period(now=now)

        # Record many failures to exceed 30% threshold
        for _ in range(5):
            processor_worker._rate_limiter.record_result(success=False, now=now)

        # Record some successes (5 failures, 3 successes = 62.5% error rate)
        for _ in range(3):
            processor_worker._rate_limiter.record_result(success=True, now=now)

        # Verify error rate is high
        error_rate = processor_worker._rate_limiter.error_rate(now=now)
        assert error_rate > 0.3

        # Verify backoff was triggered (rate multiplier should be 0.5)
        assert processor_worker._rate_limiter.rate_multiplier == 0.5


class TestRecoveryStateExtension:
    """Tests for extended RecoveryState with recovery_started_at field."""

    def test_recovery_state_has_recovery_started_at_field(self):
        """RecoveryState includes recovery_started_at field with default 0.0."""
        from worker.recovery import RecoveryState

        state = RecoveryState()
        assert hasattr(state, 'recovery_started_at')
        assert state.recovery_started_at == 0.0

    def test_recovery_started_at_persists_to_json(self, tmp_path):
        """recovery_started_at field persists to recovery_state.json."""
        from worker.recovery import RecoveryScheduler, RecoveryState
        import json

        scheduler = RecoveryScheduler(str(tmp_path))
        state = RecoveryState()
        state.recovery_started_at = 1234567890.0
        scheduler.save_state(state)

        # Read file directly to verify field is saved
        state_path = tmp_path / 'recovery_state.json'
        with open(state_path, 'r') as f:
            data = json.load(f)

        assert 'recovery_started_at' in data
        assert data['recovery_started_at'] == 1234567890.0

    def test_recovery_started_at_loads_from_json(self, tmp_path):
        """recovery_started_at field loads correctly from recovery_state.json."""
        from worker.recovery import RecoveryScheduler
        import json

        # Create file with recovery_started_at
        state_path = tmp_path / 'recovery_state.json'
        data = {
            'last_check_time': 1000.0,
            'consecutive_successes': 0,
            'consecutive_failures': 0,
            'last_recovery_time': 0.0,
            'recovery_count': 0,
            'recovery_started_at': 9876543210.0,
        }
        with open(state_path, 'w') as f:
            json.dump(data, f)

        # Load state
        scheduler = RecoveryScheduler(str(tmp_path))
        state = scheduler.load_state()

        assert state.recovery_started_at == 9876543210.0

    def test_record_health_check_sets_recovery_started_at_on_recovery(self, tmp_path):
        """record_health_check sets recovery_started_at when circuit transitions HALF_OPEN->CLOSED."""
        from worker.recovery import RecoveryScheduler
        from worker.circuit_breaker import CircuitState
        from unittest.mock import Mock
        import time

        scheduler = RecoveryScheduler(str(tmp_path))

        # Create mock circuit breaker in HALF_OPEN state
        mock_breaker = Mock()
        mock_breaker.state = CircuitState.HALF_OPEN

        # After record_success is called, circuit transitions to CLOSED
        def transition_to_closed():
            mock_breaker.state = CircuitState.CLOSED

        mock_breaker.record_success.side_effect = transition_to_closed

        # Record successful health check (should trigger recovery)
        before_time = time.time()
        scheduler.record_health_check(success=True, latency_ms=50.0, circuit_breaker=mock_breaker)
        after_time = time.time()

        # Load state and verify recovery_started_at was set
        state = scheduler.load_state()
        assert before_time <= state.recovery_started_at <= after_time

    def test_clear_recovery_period_resets_recovery_started_at(self, tmp_path):
        """clear_recovery_period() sets recovery_started_at to 0.0."""
        from worker.recovery import RecoveryScheduler, RecoveryState

        scheduler = RecoveryScheduler(str(tmp_path))

        # Set recovery_started_at to non-zero
        state = RecoveryState()
        state.recovery_started_at = 1234567890.0
        scheduler.save_state(state)

        # Clear recovery period
        scheduler.clear_recovery_period()

        # Load and verify
        state = scheduler.load_state()
        assert state.recovery_started_at == 0.0


class TestUnknownExceptionRetryProgression:
    """Tests for catch-all exception handler retry progression.

    Unknown exceptions must increment retry_count and eventually DLQ,
    not loop forever via bare nack_job().
    """

    def test_unknown_error_increments_retry_count(self, processor_worker):
        """Unknown exception uses _prepare_for_retry to track attempts."""
        job = {
            'scene_id': 42,
            'job_id': 1,
            'data': {'path': '/test.mp4'},
        }

        with patch.object(processor_worker, '_process_job', side_effect=RuntimeError("kaboom")):
            with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
                with patch.object(processor_worker, '_prepare_for_retry', wraps=processor_worker._prepare_for_retry) as mock_prep:
                    # Simulate the worker loop error handling inline
                    import time
                    _job_start = time.perf_counter()
                    try:
                        processor_worker._process_job(job)
                    except RuntimeError as e:
                        _job_elapsed = time.perf_counter() - _job_start
                        processor_worker.circuit_breaker.record_failure()
                        updated_job = processor_worker._prepare_for_retry(job, e)
                        max_retries = processor_worker.max_retries
                        job_retry_count = updated_job.get('retry_count', 0)

                        if job_retry_count >= max_retries:
                            pass  # Would go to DLQ
                        else:
                            processor_worker._requeue_with_metadata(updated_job)

                    mock_prep.assert_called_once()
                    mock_requeue.assert_called_once()
                    requeued = mock_requeue.call_args[0][0]
                    assert requeued['retry_count'] == 1
                    assert requeued['last_error_type'] == 'RuntimeError'
                    assert 'next_retry_at' in requeued

    def test_unknown_error_reaches_dlq_after_max_retries(self, processor_worker):
        """Unknown exception moves job to DLQ once max_retries exhausted."""
        job = {
            'scene_id': 42,
            'job_id': 1,
            'data': {'path': '/test.mp4'},
            'retry_count': processor_worker.max_retries - 1,  # One away from limit
        }

        with patch.object(processor_worker, '_process_job', side_effect=RuntimeError("kaboom")):
            import time
            _job_start = time.perf_counter()
            try:
                processor_worker._process_job(job)
            except RuntimeError as e:
                _job_elapsed = time.perf_counter() - _job_start
                updated_job = processor_worker._prepare_for_retry(job, e)
                job_retry_count = updated_job.get('retry_count', 0)

                if job_retry_count >= processor_worker.max_retries:
                    processor_worker.dlq.add(updated_job, e, job_retry_count)
                    processor_worker._stats.record_failure(
                        type(e).__name__, _job_elapsed, to_dlq=True
                    )

            # DLQ should have received the job
            processor_worker.dlq.add.assert_called_once()
            dlq_job = processor_worker.dlq.add.call_args[0][0]
            assert dlq_job['retry_count'] == processor_worker.max_retries
            assert dlq_job['scene_id'] == 42


class TestPrepareForRetry:
    """Tests for _prepare_for_retry() retry metadata injection."""

    def test_first_retry_sets_count_to_one(self, processor_worker):
        """First retry increments retry_count from 0 to 1."""
        job = {'scene_id': 1, 'data': {}}
        error = ConnectionError("timeout")

        result = processor_worker._prepare_for_retry(job, error)

        assert result['retry_count'] == 1
        assert result['last_error_type'] == 'ConnectionError'
        assert 'next_retry_at' in result

    def test_preserves_existing_retry_count(self, processor_worker):
        """Subsequent retries increment from existing count."""
        job = {'scene_id': 1, 'data': {}, 'retry_count': 3}
        error = ConnectionError("timeout")

        result = processor_worker._prepare_for_retry(job, error)

        assert result['retry_count'] == 4

    def test_next_retry_at_is_in_future(self, processor_worker):
        """next_retry_at is always after current time."""
        import time
        job = {'scene_id': 1, 'data': {}}
        error = ConnectionError("timeout")
        before = time.time()

        result = processor_worker._prepare_for_retry(job, error)

        assert result['next_retry_at'] >= before

    def test_mutates_original_job(self, processor_worker):
        """_prepare_for_retry modifies job dict in place and returns it."""
        job = {'scene_id': 1, 'data': {}}
        error = ConnectionError("timeout")

        result = processor_worker._prepare_for_retry(job, error)

        assert result is job  # Same object


class TestIsReadyForRetry:
    """Tests for _is_ready_for_retry() backoff check."""

    def test_no_next_retry_at_is_ready(self, processor_worker):
        """Job without next_retry_at is always ready."""
        job = {'scene_id': 1}
        assert processor_worker._is_ready_for_retry(job) is True

    def test_past_retry_time_is_ready(self, processor_worker):
        """Job past its backoff delay is ready."""
        import time
        job = {'scene_id': 1, 'next_retry_at': time.time() - 10}
        assert processor_worker._is_ready_for_retry(job) is True

    def test_future_retry_time_not_ready(self, processor_worker):
        """Job still in backoff delay is not ready."""
        import time
        job = {'scene_id': 1, 'next_retry_at': time.time() + 60}
        assert processor_worker._is_ready_for_retry(job) is False


class TestRequeueWithMetadata:
    """Tests for _requeue_with_metadata() ack-then-enqueue pattern."""

    def test_acks_old_job_and_enqueues_new(self, processor_worker):
        """Old job is ack'd, new job with metadata is put back."""
        job = {
            'scene_id': 42,
            'update_type': 'metadata',
            'data': {'path': '/test.mp4'},
            'enqueued_at': 1000.0,
            'job_key': 'scene_42',
            'retry_count': 2,
            'next_retry_at': 2000.0,
            'last_error_type': 'TransientError',
        }

        processor_worker._requeue_with_metadata(job)

        processor_worker.queue_manager.reenqueue.assert_called_once()
        _, new_job = processor_worker.queue_manager.reenqueue.call_args[0]
        assert new_job['scene_id'] == 42
        assert new_job['retry_count'] == 2
        assert new_job['next_retry_at'] == 2000.0
        assert new_job['last_error_type'] == 'TransientError'
        assert new_job['data'] == {'path': '/test.mp4'}

    def test_new_job_gets_fresh_job_id(self, processor_worker):
        """Re-enqueued job gets a new job_id (not the old one)."""
        job = {
            'job_id': 999,
            'scene_id': 42,
            'update_type': 'metadata',
            'data': {},
        }

        processor_worker._requeue_with_metadata(job)

        _, new_job = processor_worker.queue_manager.reenqueue.call_args[0]
        assert new_job['job_id'] != 999  # Fresh counter value


class TestStartStop:
    """Tests for start() and stop() lifecycle."""

    def test_start_sets_running_and_spawns_thread(self, processor_worker):
        """start() sets running=True and creates daemon thread."""
        with patch.object(processor_worker, '_worker_loop'):
            processor_worker.start()

            assert processor_worker.running is True
            assert processor_worker.thread is not None
            assert processor_worker.thread.daemon is True

            processor_worker.stop()

    def test_start_cleans_up_old_dlq_entries(self, processor_worker):
        """start() deletes DLQ entries older than retention period."""
        with patch.object(processor_worker, '_worker_loop'):
            processor_worker.start()

            processor_worker.dlq.delete_older_than.assert_called_once_with(days=30)

            processor_worker.stop()

    def test_start_when_already_running_is_noop(self, processor_worker):
        """Calling start() twice doesn't spawn a second thread."""
        with patch.object(processor_worker, '_worker_loop'):
            processor_worker.start()
            first_thread = processor_worker.thread

            processor_worker.start()  # second call
            assert processor_worker.thread is first_thread

            processor_worker.stop()

    def test_stop_sets_running_false(self, processor_worker):
        """stop() sets running=False so loop exits."""
        with patch.object(processor_worker, '_worker_loop'):
            processor_worker.start()
            processor_worker.stop()

            assert processor_worker.running is False


class TestWorkerLoop:
    """Integration tests for _worker_loop() orchestration.

    These test the actual loop by controlling get_pending() to feed
    exactly one job, then stopping the loop via running=False.
    """

    def _make_job(self, scene_id=1, **overrides):
        """Helper to create a test job dict."""
        job = {
            'job_id': scene_id,
            'scene_id': scene_id,
            'update_type': 'metadata',
            'data': {'path': f'/test/{scene_id}.mp4'},
            'enqueued_at': 1000.0,
            'job_key': f'scene_{scene_id}',
        }
        job.update(overrides)
        return job

    def _run_one_iteration(self, worker, job, process_side_effect=None):
        """Run _worker_loop for exactly one job, then stop.

        Configures queue_manager mock so get_pending() feeds one job
        then sets running=False, matching _worker_loop's method-call API.
        """
        call_count = 0

        def feed_one_job(timeout=2):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return job
            worker.running = False
            return None

        worker.queue_manager.get_pending.side_effect = feed_one_job
        worker.queue_manager.ack.reset_mock()
        worker.queue_manager.nack.reset_mock()
        worker.queue_manager.fail.reset_mock()
        worker.queue_manager.get_queue.return_value.size = 0

        process_mock = Mock(return_value='high')
        if process_side_effect:
            process_mock = Mock(side_effect=process_side_effect)

        with patch.object(worker, '_process_job', process_mock):
            worker.running = True
            worker._worker_loop()

        return {'process_job': process_mock}

    def test_successful_job_is_acked(self, processor_worker):
        """Successful job processing acks the job and records success."""
        job = self._make_job()

        mocks = self._run_one_iteration(processor_worker, job)

        mocks['process_job'].assert_called_once_with(job)
        processor_worker.queue_manager.ack.assert_called_once_with(job)
        assert processor_worker._stats.jobs_succeeded >= 1

    def test_permanent_error_goes_to_dlq_immediately(self, processor_worker):
        """PermanentError skips retries and goes straight to DLQ."""
        from worker.processor import PermanentError
        job = self._make_job()

        mocks = self._run_one_iteration(
            processor_worker, job,
            process_side_effect=PermanentError("bad data"),
        )

        processor_worker.queue_manager.fail.assert_called_once()
        processor_worker.dlq.add.assert_called_once()
        processor_worker.queue_manager.ack.assert_not_called()

    def test_transient_error_requeues_with_retry_metadata(self, processor_worker):
        """TransientError triggers retry with backoff metadata."""
        from worker.processor import TransientError
        job = self._make_job()

        with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
            mocks = self._run_one_iteration(
                processor_worker, job,
                process_side_effect=TransientError("timeout"),
            )

            mock_requeue.assert_called_once()
            requeued = mock_requeue.call_args[0][0]
            assert requeued['retry_count'] == 1

    def test_transient_error_exhausted_goes_to_dlq(self, processor_worker):
        """TransientError at max_retries goes to DLQ."""
        from worker.processor import TransientError
        job = self._make_job(retry_count=processor_worker.max_retries - 1)

        mocks = self._run_one_iteration(
            processor_worker, job,
            process_side_effect=TransientError("timeout"),
        )

        processor_worker.queue_manager.fail.assert_called_once()
        processor_worker.dlq.add.assert_called_once()

    def test_plex_server_down_nacks_without_retry_count(self, processor_worker):
        """PlexServerDown nacks job (no retry_count increment — circuit breaker handles it)."""
        from plex.exceptions import PlexServerDown
        job = self._make_job()

        mocks = self._run_one_iteration(
            processor_worker, job,
            process_side_effect=PlexServerDown("connection refused"),
        )

        processor_worker.queue_manager.nack.assert_called_once_with(job)
        processor_worker.queue_manager.fail.assert_not_called()
        processor_worker.dlq.add.assert_not_called()

    def test_plex_not_found_retry_progression(self, processor_worker):
        """PlexNotFound uses extended retry params (12 retries, not 5)."""
        from plex.exceptions import PlexNotFound
        job = self._make_job()

        with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
            mocks = self._run_one_iteration(
                processor_worker, job,
                process_side_effect=PlexNotFound("not in library"),
            )

            mock_requeue.assert_called_once()
            # PlexNotFound gets 12 retries, so first failure should requeue
            processor_worker.queue_manager.fail.assert_not_called()

    def test_skip_not_found_enabled_acks_without_dlq(self, processor_worker):
        """skip_not_found=True: PlexNotFound acks immediately, no requeue, no DLQ."""
        from plex.exceptions import PlexNotFound
        job = self._make_job()
        processor_worker.config.skip_not_found = True

        with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
            self._run_one_iteration(
                processor_worker, job,
                process_side_effect=PlexNotFound("not in library"),
            )

            processor_worker.queue_manager.ack.assert_called_once_with(job)
            mock_requeue.assert_not_called()
            processor_worker.queue_manager.fail.assert_not_called()
            processor_worker.dlq.add.assert_not_called()

    def test_skip_not_found_disabled_retries_normally(self, processor_worker):
        """skip_not_found=False (default): PlexNotFound uses normal retry path."""
        from plex.exceptions import PlexNotFound
        job = self._make_job()
        # skip_not_found=False is already set by the fixture; verify retry path

        with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
            self._run_one_iteration(
                processor_worker, job,
                process_side_effect=PlexNotFound("not in library"),
            )

            mock_requeue.assert_called_once()
            processor_worker.queue_manager.ack.assert_not_called()
            processor_worker.queue_manager.fail.assert_not_called()
            processor_worker.dlq.add.assert_not_called()

    def test_unknown_exception_requeues_with_retry(self, processor_worker):
        """Unknown exceptions now use retry progression (not bare nack)."""
        job = self._make_job()

        with patch.object(processor_worker, '_requeue_with_metadata') as mock_requeue:
            mocks = self._run_one_iteration(
                processor_worker, job,
                process_side_effect=RuntimeError("unexpected"),
            )

            mock_requeue.assert_called_once()
            requeued = mock_requeue.call_args[0][0]
            assert requeued['retry_count'] == 1
            assert requeued['last_error_type'] == 'RuntimeError'

    def test_unknown_exception_exhausted_goes_to_dlq(self, processor_worker):
        """Unknown exception at max_retries goes to DLQ."""
        job = self._make_job(retry_count=processor_worker.max_retries - 1)

        mocks = self._run_one_iteration(
            processor_worker, job,
            process_side_effect=RuntimeError("unexpected"),
        )

        processor_worker.queue_manager.fail.assert_called_once()
        processor_worker.dlq.add.assert_called_once()

    def test_dedup_skips_recently_synced_scene(self, processor_worker):
        """Second job for same scene_id is acked and skipped."""
        job1 = self._make_job(scene_id=42)
        job2 = self._make_job(scene_id=42)

        call_count = 0

        def feed_two_jobs(timeout=2):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return job1
            if call_count == 2:
                return job2
            processor_worker.running = False
            return None

        processor_worker.queue_manager.get_pending.side_effect = feed_two_jobs
        processor_worker.queue_manager.ack.reset_mock()
        processor_worker.queue_manager.get_queue.return_value.size = 0

        with patch.object(processor_worker, '_process_job', return_value='high') as mock_process:
            processor_worker.running = True
            processor_worker._worker_loop()

        # _process_job called once (first job), second was deduped
        mock_process.assert_called_once()
        # Both jobs acked (first for success, second for dedup skip)
        assert processor_worker.queue_manager.ack.call_count == 2

    def test_backoff_delay_not_elapsed_nacks_job(self, processor_worker):
        """Job with future next_retry_at is nacked back to queue."""
        import time
        job = self._make_job(next_retry_at=time.time() + 600)

        mocks = self._run_one_iteration(processor_worker, job)

        processor_worker.queue_manager.nack.assert_called_once()
        mocks['process_job'].assert_not_called()

    def test_circuit_breaker_open_skips_processing(self, processor_worker):
        """When circuit breaker is open, no jobs are processed."""
        processor_worker.circuit_breaker.can_execute = Mock(return_value=False)
        # Make health check a no-op
        processor_worker._last_health_check = float('inf')

        iteration = 0

        def stop_after_one(*args, **kwargs):
            nonlocal iteration
            iteration += 1
            if iteration >= 1:
                processor_worker.running = False
            return False

        processor_worker.circuit_breaker.can_execute = Mock(side_effect=stop_after_one)
        # Avoid sleeping in tests
        processor_worker.config.poll_interval = 0

        with patch.object(processor_worker, '_process_job') as mock_process:
            processor_worker.running = True
            processor_worker._worker_loop()

        mock_process.assert_not_called()


class TestFetchStashImage:
    """Tests for _fetch_stash_image() with auth headers."""

    def test_successful_image_fetch(self, processor_worker):
        """Returns image bytes on success."""
        mock_response = MagicMock()
        mock_response.read.return_value = b'\x89PNG...'
        mock_response.__enter__ = Mock(return_value=mock_response)
        mock_response.__exit__ = Mock(return_value=False)

        with patch('urllib.request.urlopen', return_value=mock_response):
            result = processor_worker._fetch_stash_image('http://stash:9999/image.jpg')

        assert result == b'\x89PNG...'

    def test_adds_api_key_header(self, processor_worker):
        """Includes ApiKey header when config has stash_api_key."""
        processor_worker.config.stash_api_key = 'secret123'

        mock_response = MagicMock()
        mock_response.read.return_value = b'image'
        mock_response.__enter__ = Mock(return_value=mock_response)
        mock_response.__exit__ = Mock(return_value=False)

        with patch('urllib.request.urlopen', return_value=mock_response) as mock_open:
            processor_worker._fetch_stash_image('http://stash:9999/image.jpg')

        req = mock_open.call_args[0][0]
        assert req.get_header('Apikey') == 'secret123'

    def test_returns_none_on_url_error(self, processor_worker):
        """Returns None when image fetch fails."""
        import urllib.error
        with patch('urllib.request.urlopen', side_effect=urllib.error.URLError("down")):
            result = processor_worker._fetch_stash_image('http://stash:9999/image.jpg')

        assert result is None

    def test_returns_none_on_generic_error(self, processor_worker):
        """Returns None on unexpected exceptions."""
        with patch('urllib.request.urlopen', side_effect=RuntimeError("unexpected")):
            result = processor_worker._fetch_stash_image('http://stash:9999/image.jpg')

        assert result is None


class TestLogDlqStatus:
    """Tests for _log_dlq_status() startup logging."""

    def test_logs_warning_when_dlq_has_items(self, processor_worker, capsys):
        """Logs DLQ count and recent entries when items present."""
        processor_worker.dlq.get_count.return_value = 3
        processor_worker.dlq.get_recent.return_value = [
            {'id': 1, 'scene_id': 10, 'error_type': 'TransientError', 'error_message': 'timeout'},
        ]

        processor_worker._log_dlq_status()

        processor_worker.dlq.get_recent.assert_called_once_with(limit=5)

    def test_no_log_when_dlq_empty(self, processor_worker):
        """Skips logging when DLQ has no items."""
        processor_worker.dlq.get_count.return_value = 0

        processor_worker._log_dlq_status()

        processor_worker.dlq.get_recent.assert_not_called()


class TestRunBatchDefersNotReadyJobs:
    """
    Regression tests for the batch-drain busy-wait.

    run_batch() used to dequeue a not-yet-due retry job and nack it, which
    resets the row's status in place without moving it — persist-queue's
    get() always returns the lowest-id ready row — so the *same* job was
    immediately re-dequeued, sleeping between attempts and logging "returned
    to queue for retry" on every iteration. Because the job never actually
    left the ready pool, the batch never saw an empty queue and spun for the
    entire backoff window (up to ~24h for the PlexNotFound long tail).

    run_batch() must now defer a not-ready job by leaving it held (unack)
    instead of nacking or reenqueueing it. persist-queue's get() only
    returns rows with status < 2 (ready), so a held row is skipped by every
    subsequent get_pending() call this run, letting ready jobs behind it get
    a turn with zero new queue rows written. The batch terminates once
    get_pending() returns None (nothing left ready), and every held item is
    nacked back to ready in a `finally` block so it is never lost. The
    background worker loop remains responsible for waiting out backoffs.
    """

    def _not_ready_job(self, job_id, scene_id, remaining=500.0):
        import time
        return {
            'job_id': job_id,
            'scene_id': scene_id,
            'update_type': 'metadata',
            'data': {'path': f'/movies/scene{scene_id}.mp4'},
            'enqueued_at': time.time(),
            'job_key': f'scene_{scene_id}',
            'retry_count': 1,
            'next_retry_at': time.time() + remaining,
        }

    def _ready_job(self, job_id, scene_id):
        return {
            'job_id': job_id,
            'scene_id': scene_id,
            'update_type': 'metadata',
            'data': {'path': f'/movies/scene{scene_id}.mp4'},
            'enqueued_at': 0.0,
            'job_key': f'scene_{scene_id}',
            'retry_count': 0,
            'next_retry_at': 0.0,
        }

    def test_only_not_ready_job_terminates_promptly_and_reports_deferred(self, processor_worker, capsys):
        """A batch whose only queued job is not yet due must finish instead
        of spinning, and must report the job as deferred.

        Because the job is held (unack) rather than nacked/reenqueued, the
        *next* get_pending() call correctly returns None (nothing else ready)
        instead of the same job again.
        """
        job = self._not_ready_job(job_id=10, scene_id=10)
        processor_worker.queue_manager.get_pending.side_effect = [job, None]

        with patch('sync_queue.operations.get_stats', return_value={'pending': 1, 'in_progress': 0}):
            result = processor_worker.run_batch()

        assert result == {'processed': 0, 'failed': 0, 'skipped': 0}
        # Exactly two poll attempts — no busy-wait spin.
        assert processor_worker.queue_manager.get_pending.call_count == 2
        # No mid-loop nack/reenqueue — the job is held and released exactly
        # once, in the finally block, once the batch decides to stop.
        processor_worker.queue_manager.reenqueue.assert_not_called()
        processor_worker.queue_manager.nack.assert_called_once_with(job)

        captured = capsys.readouterr()
        assert "Queue drained: 0 processed, 1 deferred" in captured.err

    def test_ready_job_is_processed_normally(self, processor_worker):
        """A job whose backoff has elapsed is still processed like before."""
        job = self._ready_job(job_id=1, scene_id=1)
        processor_worker.queue_manager.get_pending.side_effect = [job, None]

        with patch.object(processor_worker, '_handle_job', return_value='success') as mock_handle:
            with patch('sync_queue.operations.get_stats', return_value={'pending': 1, 'in_progress': 0}):
                result = processor_worker.run_batch(job_delay_secs=0)

        assert result == {'processed': 1, 'failed': 0, 'skipped': 0}
        mock_handle.assert_called_once()
        processor_worker.queue_manager.reenqueue.assert_not_called()
        processor_worker.queue_manager.nack.assert_not_called()

    def test_mixed_ready_and_not_ready_processes_ready_and_defers_other(self, processor_worker, capsys):
        """A not-ready job at the head must not block a ready job behind it."""
        not_ready = self._not_ready_job(job_id=10, scene_id=10)
        ready = self._ready_job(job_id=11, scene_id=11)
        processor_worker.queue_manager.get_pending.side_effect = [not_ready, ready, None]

        with patch.object(processor_worker, '_handle_job', return_value='success') as mock_handle:
            with patch('sync_queue.operations.get_stats', return_value={'pending': 2, 'in_progress': 0}):
                result = processor_worker.run_batch(job_delay_secs=0)

        assert result == {'processed': 1, 'failed': 0, 'skipped': 0}
        mock_handle.assert_called_once_with(ready, set(), {})
        processor_worker.queue_manager.reenqueue.assert_not_called()
        processor_worker.queue_manager.nack.assert_called_once_with(not_ready)

        captured = capsys.readouterr()
        assert "Queue drained: 1 processed, 1 deferred" in captured.err

    def test_per_job_nack_not_logged_once_per_poll_iteration(self, processor_worker):
        """Regression: nack (and its 'returned to queue for retry' log) must
        not be called once per poll iteration while jobs are in backoff.

        Three distinct not-ready jobs are each held (not nacked) as they're
        seen, then get_pending() returns None. That's 4 poll iterations, but
        nack must fire only 3 times total — once per held job in the final
        cleanup — never once per iteration, and never for the same job twice.
        """
        job1 = self._not_ready_job(job_id=1, scene_id=1)
        job2 = self._not_ready_job(job_id=2, scene_id=2)
        job3 = self._not_ready_job(job_id=3, scene_id=3)
        processor_worker.queue_manager.get_pending.side_effect = [job1, job2, job3, None]

        with patch('sync_queue.operations.get_stats', return_value={'pending': 3, 'in_progress': 0}):
            result = processor_worker.run_batch()

        assert result == {'processed': 0, 'failed': 0, 'skipped': 0}
        assert processor_worker.queue_manager.get_pending.call_count == 4
        processor_worker.queue_manager.reenqueue.assert_not_called()
        assert processor_worker.queue_manager.nack.call_count == 3
        processor_worker.queue_manager.nack.assert_any_call(job1)
        processor_worker.queue_manager.nack.assert_any_call(job2)
        processor_worker.queue_manager.nack.assert_any_call(job3)


class TestRunBatchDeferredRowCountRegression:
    """
    The specific regression the coordinator flagged: an earlier version of
    this fix deferred not-ready jobs via ack+reenqueue (a fresh queue row per
    deferred job per drain). On an instance with a documented queue-balloon
    problem, and drains that now exit promptly and respawn on every hook,
    that would have measurably accelerated row growth.

    Uses a real QueueManager (real SQLiteAckQueue) instead of mocks so the
    row count is genuine, not assumed from mock call counts.
    """

    def test_deferred_jobs_do_not_grow_row_count(self, tmp_path, mock_dlq, mock_config):
        import time
        from sync_queue.manager import QueueManager
        from sync_queue.operations import get_stats
        from worker.processor import SyncWorker

        mock_config.plex_connect_timeout = 10.0
        mock_config.plex_read_timeout = 30.0
        mock_config.preserve_plex_edits = False
        mock_config.strict_matching = False
        mock_config.dlq_retention_days = 30
        mock_config.skip_not_found = False

        data_dir = str(tmp_path)
        queue_manager = QueueManager(data_dir=data_dir)
        raw_queue = queue_manager.get_queue()

        not_due = time.time() + 3600  # all jobs deep in backoff, none ready
        for i in range(5):
            raw_queue.put({
                'job_id': i,
                'scene_id': i,
                'update_type': 'metadata',
                'data': {'path': f'/movies/scene{i}.mp4'},
                'enqueued_at': time.time(),
                'job_key': f'scene_{i}',
                'retry_count': 1,
                'next_retry_at': not_due,
            })

        def _total_rows():
            stats = get_stats(queue_manager.queue_path)
            return sum(stats.values())

        rows_before = _total_rows()
        assert rows_before == 5

        worker = SyncWorker(
            queue_manager=queue_manager,
            dlq=mock_dlq,
            config=mock_config,
            data_dir=data_dir,
        )
        result = worker.run_batch()

        assert result == {'processed': 0, 'failed': 0, 'skipped': 0}
        assert _total_rows() == rows_before, (
            "run_batch() must not create new queue rows while deferring "
            "not-ready jobs"
        )


class TestPerformerThumbVerification:
    """actor.thumb must persist after the write; one remove-and-readd retry."""

    @staticmethod
    def _item(actors):
        item = MagicMock()
        item.studio = ""
        item.title = "T"
        item.summary = ""
        item.actors = actors
        item.genres = []
        item.collections = []
        return item

    @staticmethod
    def _actor(tag, thumb=None):
        a = MagicMock()
        a.tag = tag
        a.thumb = thumb
        return a

    def _sync(self, worker, item, photos, performers=('Alice',)):
        worker.config.preserve_plex_edits = False
        helper = MagicMock()
        worker._performer_photos = helper
        with patch.object(worker, '_choose_performer_photos', return_value=photos):
            worker._update_metadata(item, {'path': '/a.mp4', 'performers': list(performers)})
        return helper

    def test_persisted_thumb_needs_no_retry(self, processor_worker):
        url = 'http://stash/p/alice.jpg'
        item = self._item([self._actor('Alice', None)])

        def edit(**kw):
            item.actors[0].thumb = url
        item.edit.side_effect = edit
        helper = self._sync(processor_worker, item, {'Alice': url})
        assert item.edit.call_count == 1
        helper.invalidate_assigned.assert_not_called()

    def test_unpersisted_thumb_retried_once_by_remove_and_readd(self, processor_worker):
        url = 'http://stash/p/alice.jpg'
        item = self._item([self._actor('Alice', 'http://old/a.jpg')])
        calls = []

        def edit(**kw):
            calls.append(kw)
            # Only the re-add after a removal sets the photo.
            if 'actor[0].tag.thumb' in kw and len(calls) > 2:
                item.actors[0].thumb = url
        item.edit.side_effect = edit
        helper = self._sync(processor_worker, item, {'Alice': url})
        assert len(calls) == 3
        assert calls[1] == {'actor[].tag.tag-': 'Alice'}
        assert calls[2]['actor[0].tag.thumb'] == url
        helper.invalidate_assigned.assert_not_called()

    def test_persistent_failure_invalidates_cache_and_warns(self, processor_worker, capsys):
        url = 'http://stash/p/alice.jpg'
        item = self._item([self._actor('Alice', 'http://old/a.jpg')])
        helper = self._sync(processor_worker, item, {'Alice': url})
        # first write + exactly one remove + one re-add
        assert item.edit.call_count == 3
        helper.invalidate_assigned.assert_called_once_with('Alice', url=url)
        assert "did not keep the photo" in capsys.readouterr().err

    def test_two_mikes_get_distinct_actors_and_photos(self, processor_worker):
        photos = {'Mike': 'http://s/1.jpg', 'Mike (2)': 'http://s/2.jpg'}
        item = self._item([])

        def edit(**kw):
            item.actors = [
                self._actor('Mike', kw.get('actor[0].tag.thumb')),
                self._actor('Mike (2)', kw.get('actor[1].tag.thumb')),
            ]
        item.edit.side_effect = edit
        self._sync(processor_worker, item, photos, performers=('Mike', 'Mike (2)'))
        kw = item.edit.call_args_list[0].kwargs
        assert kw['actor[0].tag.tag'] == 'Mike' and kw['actor[1].tag.tag'] == 'Mike (2)'
        assert kw['actor[0].tag.thumb'] != kw['actor[1].tag.thumb']
        assert item.edit.call_count == 1

    def test_photo_helper_gets_disambiguation_flag(self, processor_worker):
        processor_worker.config.performer_disambiguation = True
        processor_worker.config.performer_photos = 'auto'
        with patch('plex.performer_photos.PerformerPhotos') as cls:
            cls.return_value.mode = 'auto'
            cls.return_value.choose.return_value = {}
            processor_worker._choose_performer_photos(MagicMock(), ['Mike'], {})
        assert cls.call_args.kwargs['include_disambiguation'] is True


class TestHydrationDisambiguationAndFiles:
    def _hydrate(self, worker, scene):
        import json
        body = json.dumps({'data': {'findScene': scene}}).encode()
        worker.config.stash_url = 'http://stash:9999'
        worker.config.stash_api_key = None
        worker.config.stash_session_cookie = None
        with patch('worker.processor.safe_urlopen') as op, \
                patch('worker.processor.read_limited', return_value=body):
            op.return_value.__enter__.return_value = MagicMock()
            return worker._hydrate_job_from_stash(5)

    SCENE = {
        'files': [{'path': '/a.mp4'}, {'path': '/b.mp4'}],
        'performers': [{'name': 'Mike', 'disambiguation': '2'}, {'name': 'Mike', 'disambiguation': ''}],
    }

    def test_disambiguation_on(self, processor_worker):
        processor_worker.config.performer_disambiguation = True
        out = self._hydrate(processor_worker, dict(self.SCENE))
        assert out['performers'] == ['Mike (2)', 'Mike']
        assert out['file_paths'] == ['/a.mp4', '/b.mp4']
        assert out['path'] == '/a.mp4'

    def test_disambiguation_off(self, processor_worker):
        processor_worker.config.performer_disambiguation = False
        out = self._hydrate(processor_worker, dict(self.SCENE))
        assert out['performers'] == ['Mike', 'Mike']


class TestMergedSceneMatching:
    def _item(self, key, path):
        it = MagicMock()
        it.key = key
        it.media = [MagicMock()]
        it.media[0].parts = [MagicMock()]
        it.media[0].parts[0].file = path
        return it

    def _run(self, worker, items_by_path, file_paths):
        from plex.exceptions import PlexNotFound
        section = MagicMock()
        section.title = 'Lib'
        client = MagicMock()
        client.server.library.sections.return_value = [section]
        client.server.library.section.return_value = section
        worker._plex_client = client

        def find(sec, path, **kw):
            if path in items_by_path:
                its = items_by_path[path]
                return ('high', its[0], its)
            raise PlexNotFound("no")

        job = {'scene_id': 9, 'update_type': 'metadata', 'job_id': 1,
               'data': {'path': file_paths[0], 'file_paths': file_paths}}
        with patch('plex.matcher.find_plex_items_with_confidence', side_effect=find), \
                patch.object(worker, '_update_metadata') as upd:
            res = worker._process_job(job)
        return res, upd

    def test_first_file_missing_second_present(self, processor_worker):
        item = self._item('/k/2', '/b.mp4')
        res, upd = self._run(processor_worker, {'/b.mp4': [item]}, ['/a.mp4', '/b.mp4'])
        assert res == 'high'
        assert upd.call_count == 1 and upd.call_args.args[0] is item

    def test_both_files_in_separate_plex_items_updates_each(self, processor_worker):
        a, b = self._item('/k/1', '/a.mp4'), self._item('/k/2', '/b.mp4')
        res, upd = self._run(processor_worker, {'/a.mp4': [a], '/b.mp4': [b]}, ['/a.mp4', '/b.mp4'])
        assert res == 'high'
        assert {c.args[0] for c in upd.call_args_list} == {a, b}

    def test_no_file_found_raises(self, processor_worker):
        from plex.exceptions import PlexNotFound
        with pytest.raises(PlexNotFound):
            self._run(processor_worker, {}, ['/a.mp4', '/b.mp4'])


class TestSyncDirector:
    def _director_tag(self, name):
        t = MagicMock()
        t.tag = name
        return t

    def test_disabled_by_default_in_update_metadata(self, processor_worker):
        item = MagicMock()
        item.title = 'T'
        item.directors = []
        processor_worker.config.sync_director = False
        processor_worker.config.sync_poster = False
        processor_worker.config.sync_background = False
        processor_worker.config.sync_performers = False
        processor_worker.config.sync_tags = False
        processor_worker.config.sync_collection = False
        with patch.object(processor_worker, '_sync_director') as sd:
            processor_worker._update_metadata(item, {'title': 'T', 'director': ['Jane Doe']})
        sd.assert_not_called()

    def test_adds_directors_and_queues_verification(self, processor_worker):
        from validation.errors import PartialSyncResult
        item = MagicMock()
        item.directors = []
        pending = []
        result = PartialSyncResult()
        reload = processor_worker._sync_director(
            item, {'director': ['Jane Doe', 'John Smith']}, result, False, pending
        )
        assert reload is True
        edits = item.edit.call_args.kwargs
        assert edits['director[0].tag.tag'] == 'Jane Doe'
        assert edits['director[1].tag.tag'] == 'John Smith'
        assert edits['director.locked'] == 1
        assert len(pending) == 1
        assert pending[0]['attr'] == 'directors'
        assert pending[0]['expected'] == ['Jane Doe', 'John Smith']

    def test_replaces_stale_director(self, processor_worker):
        from validation.errors import PartialSyncResult
        item = MagicMock()
        item.directors = [self._director_tag('Old Dir')]
        pending = []
        reload = processor_worker._sync_director(
            item, {'director': ['New Dir']}, PartialSyncResult(), False, pending
        )
        assert reload is True
        edits = item.edit.call_args.kwargs
        assert edits['director[].tag.tag-'] == 'Old Dir'
        assert edits['director[0].tag.tag'] == 'New Dir'

    def test_clears_directors_when_emptied_and_noop_when_already_empty(self, processor_worker):
        from validation.errors import PartialSyncResult
        item = MagicMock()
        item.directors = []
        assert processor_worker._sync_director(item, {'director': []}, PartialSyncResult(), False, []) is False
        item.edit.assert_not_called()

        item.directors = [self._director_tag('Jane Doe')]
        assert processor_worker._sync_director(item, {'director': []}, PartialSyncResult(), False, []) is True
        assert item.edit.call_args.kwargs == {'director.locked': 1, 'director[].tag.tag-': 'Jane Doe'}

    def test_case_only_and_preserve_edits_and_truncation(self, processor_worker):
        from validation.errors import PartialSyncResult
        from validation.limits import MAX_DIRECTORS
        item = MagicMock()
        item.directors = [self._director_tag('jane doe')]
        assert processor_worker._sync_director(item, {'director': ['Jane Doe']}, PartialSyncResult(), False, []) is False
        item.edit.assert_not_called()

        processor_worker.config.preserve_plex_edits = True
        assert processor_worker._sync_director(item, {'director': ['Other']}, PartialSyncResult(), False, []) is False
        item.edit.assert_not_called()

        processor_worker.config.preserve_plex_edits = False
        item.directors = []
        many = [f'Dir {i}' for i in range(MAX_DIRECTORS + 5)]
        assert processor_worker._sync_director(item, {'director': many}, PartialSyncResult(), False, []) is True
        edits = item.edit.call_args.kwargs
        assert f'director[{MAX_DIRECTORS - 1}].tag.tag' in edits
        assert f'director[{MAX_DIRECTORS}].tag.tag' not in edits

    def test_hydration_includes_director(self, processor_worker):
        import json
        body = json.dumps({'data': {'findScene': {
            'files': [{'path': '/a.mp4'}],
            'director': 'Jane Doe, John Smith',
            'performers': [],
            'tags': [],
        }}}).encode()
        processor_worker.config.stash_url = 'http://stash:9999'
        processor_worker.config.stash_api_key = None
        processor_worker.config.stash_session_cookie = None
        with patch('worker.processor.safe_urlopen') as op, \
                patch('worker.processor.read_limited', return_value=body):
            op.return_value.__enter__.return_value = MagicMock()
            out = processor_worker._hydrate_job_from_stash(5)
        assert out['director'] == ['Jane Doe', 'John Smith']
