"""Regression tests for worker/plex audit findings (H10, H11, M15, M16, M17, M18, L5, L6)."""

import io
import json
import os
import time
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def worker(mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
    from worker.processor import SyncWorker

    mock_config.plex_connect_timeout = 10.0
    mock_config.plex_read_timeout = 30.0
    mock_config.preserve_plex_edits = False
    mock_config.strict_matching = False
    mock_config.dlq_retention_days = 30
    mock_config.skip_not_found = False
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
    mock_config.plex_libraries = ['Movies']
    mock_config.stash_url = 'http://stash.local:9999'
    mock_config.stash_api_key = None
    mock_config.stash_session_cookie = None

    w = SyncWorker(
        queue_manager=mock_queue_manager,
        dlq=mock_dlq,
        config=mock_config,
        data_dir=str(tmp_path),
    )
    yield w
    w.close()


def _tag_obj(name: str) -> MagicMock:
    m = MagicMock()
    m.tag = name
    return m


def _base_plex_item():
    item = MagicMock()
    item.title = 'Test Scene'
    item.studio = ''
    item.summary = ''
    item.tagline = None
    item.originallyAvailableAt = None
    item.actors = []
    item.genres = []
    item.collections = []
    item.thumb = None
    item.art = None
    item.userRating = None
    return item


# =============================================================================
# H10: _sync_performers / _sync_tags / _sync_collection diff & clear
# =============================================================================

class TestH10TagRemovalAndDiff:
    def test_performers_full_clear_with_existing_sends_tag_minus_and_locked(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.actors = [_tag_obj('Alice'), _tag_obj('Bob')]
        result = PartialSyncResult()

        needs_reload = worker._sync_performers(item, {'performers': []}, result, False, [])

        assert needs_reload is True
        assert 'performers' in result.fields_updated
        item.edit.assert_called_once_with(**{
            'actor.locked': 1,
            'actor[].tag.tag-': 'Alice,Bob',
        })

    def test_performers_full_clear_when_empty_sends_locked_only(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        result = PartialSyncResult()

        worker._sync_performers(item, {'performers': None}, result, False, [])

        item.edit.assert_called_once_with(**{'actor.locked': 1})

    def test_performers_partial_diff_removes_stale_and_adds_new(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.actors = [_tag_obj('Alice'), _tag_obj('Bob')]
        result = PartialSyncResult()
        pending = []

        needs_reload = worker._sync_performers(
            item, {'performers': ['Alice', 'Charlie']}, result, False, pending
        )

        assert needs_reload is True
        item.edit.assert_called_once_with(**{
            'actor[0].tag.tag': 'Alice',
            'actor[1].tag.tag': 'Charlie',
            'actor[].tag.tag-': 'Bob',
            'actor.locked': 1,
        })
        assert len(pending) == 1
        assert pending[0]['expected'] == ['Charlie']

    def test_performers_removal_only_still_edits_and_records_success(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.actors = [_tag_obj('Alice'), _tag_obj('Bob')]
        result = PartialSyncResult()
        pending = []

        needs_reload = worker._sync_performers(
            item, {'performers': ['Alice']}, result, False, pending
        )

        assert needs_reload is True
        assert 'performers' in result.fields_updated
        assert pending == []
        item.edit.assert_called_once_with(**{
            'actor[0].tag.tag': 'Alice',
            'actor[].tag.tag-': 'Bob',
            'actor.locked': 1,
        })

    def test_tags_full_clear_with_existing_sends_tag_minus_and_locked(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.genres = [_tag_obj('TagA'), _tag_obj('TagB')]
        result = PartialSyncResult()

        needs_reload = worker._sync_tags(item, {'tags': []}, result, False, [])

        assert needs_reload is True
        item.edit.assert_called_once_with(**{
            'genre.locked': 1,
            'genre[].tag.tag-': 'TagA,TagB',
        })

    def test_tags_partial_diff_removes_stale_and_adds_new(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.genres = [_tag_obj('TagA'), _tag_obj('TagB')]
        result = PartialSyncResult()
        pending = []

        needs_reload = worker._sync_tags(
            item, {'tags': ['TagB', 'TagC']}, result, False, pending
        )

        assert needs_reload is True
        item.edit.assert_called_once_with(**{
            'genre[0].tag.tag': 'TagB',
            'genre[1].tag.tag': 'TagC',
            'genre[].tag.tag-': 'TagA',
            'genre.locked': 1,
        })
        assert pending[0]['expected'] == ['TagC']

    def test_collection_change_removes_old_and_locks(self, worker):
        from validation.errors import PartialSyncResult

        item = _base_plex_item()
        item.collections = [_tag_obj('Old Studio')]
        result = PartialSyncResult()
        # Only the plugin's own collections are taken off: Stash knows
        # 'Old Studio' as a studio, so its collection is one of them.
        worker._get_studio_collections()._studio_names['old studio'] = True

        needs_reload = worker._sync_collection(item, {'studio': 'New Studio'}, result)

        assert needs_reload is True
        assert 'collection' in result.fields_updated
        item.edit.assert_called_once_with(**{
            'collection[0].tag.tag': 'New Studio',
            'collection[].tag.tag-': 'Old Studio',
            'collection.locked': 1,
        })


# =============================================================================
# H11: Library section lookup only swallows NotFound / 404
# =============================================================================

class TestH11LibrarySectionExceptionPropagation:
    def test_transient_connection_error_propagates_for_retry(self, worker):
        import requests.exceptions
        from plex.exceptions import PlexTemporaryError

        mock_client = MagicMock()
        mock_client.server.library.section.side_effect = requests.exceptions.ConnectionError(
            "Connection timed out"
        )
        worker._plex_client = mock_client

        job = {'scene_id': 1, 'update_type': 'metadata', 'data': {'path': '/media/a.mp4'}}
        with pytest.raises(PlexTemporaryError):
            worker._process_job(job)

    def test_http_500_propagates_as_transient(self, worker):
        import requests.exceptions
        from plex.exceptions import PlexTemporaryError

        resp = MagicMock()
        resp.status_code = 500
        err = requests.exceptions.HTTPError("500 Server Error", response=resp)

        mock_client = MagicMock()
        mock_client.server.library.section.side_effect = err
        worker._plex_client = mock_client

        job = {'scene_id': 1, 'update_type': 'metadata', 'data': {'path': '/media/a.mp4'}}
        with pytest.raises(PlexTemporaryError):
            worker._process_job(job)

    def test_plexapi_not_found_raises_permanent_when_all_missing(self, worker):
        from plexapi.exceptions import NotFound
        from worker.processor import PermanentError

        mock_client = MagicMock()
        mock_client.server.library.section.side_effect = NotFound("Section not found")
        worker._plex_client = mock_client

        job = {'scene_id': 1, 'update_type': 'metadata', 'data': {'path': '/media/a.mp4'}}
        with pytest.raises(PermanentError):
            worker._process_job(job)

    def test_http_404_treated_as_missing_section(self, worker):
        import requests.exceptions
        from worker.processor import PermanentError

        resp = MagicMock()
        resp.status_code = 404
        err = requests.exceptions.HTTPError("404 Not Found", response=resp)

        mock_client = MagicMock()
        mock_client.server.library.section.side_effect = err
        worker._plex_client = mock_client

        job = {'scene_id': 1, 'update_type': 'metadata', 'data': {'path': '/media/a.mp4'}}
        with pytest.raises(PermanentError):
            worker._process_job(job)


# =============================================================================
# M15: SyncWorker.close() resource cleanup
# =============================================================================

class TestM15SyncWorkerClose:
    def test_close_closes_caches_and_plex_client(self, worker):
        worker._get_caches()
        mock_client = MagicMock()
        worker._plex_client = mock_client

        assert worker._library_cache is not None
        assert worker._match_cache is not None

        worker.close()

        assert worker._library_cache is None
        assert worker._match_cache is None
        assert worker._plex_client is None
        mock_client.close.assert_called_once()

    def test_stop_calls_close(self, worker):
        worker._get_caches()
        with patch.object(worker, 'close', wraps=worker.close) as spy_close:
            worker.stop()
        spy_close.assert_called_once()
        assert worker._library_cache is None

    def test_run_batch_calls_close_in_finally(self, worker):
        worker._get_caches()
        worker.queue_manager.get_pending.return_value = None
        with patch('sync_queue.operations.get_stats', return_value={'pending': 1, 'in_progress': 0}):
            with patch.object(worker, 'close', wraps=worker.close) as spy_close:
                worker.run_batch()
        spy_close.assert_called_once()
        assert worker._library_cache is None


# =============================================================================
# M16: preserve_plex_edits guards clears and populated non-core fields
# =============================================================================

class TestM16PreservePlexEdits:
    def test_preserve_mode_skips_clearing_core_fields(self, worker):
        worker.config.preserve_plex_edits = True
        item = _base_plex_item()
        item.studio = 'Existing Studio'
        item.summary = 'Existing Summary'
        item.tagline = 'Existing Tagline'
        from datetime import datetime
        item.originallyAvailableAt = datetime(2023, 1, 1)

        edits = worker._build_core_edits(item, {
            'studio': None,
            'details': '',
            'tagline': None,
            'date': '',
        })

        assert edits == {}

    def test_preserve_mode_skips_populated_performers_tags_collection_and_images(self, worker):
        worker.config.preserve_plex_edits = True
        item = _base_plex_item()
        item.studio = 'Existing Studio'
        item.actors = [_tag_obj('Existing Actor')]
        item.genres = [_tag_obj('Existing Tag')]
        item.collections = [_tag_obj('Existing Studio')]
        item.thumb = '/library/metadata/1/thumb/123'
        item.art = '/library/metadata/1/art/123'

        with patch.object(worker, '_fetch_stash_image') as mock_fetch:
            worker._update_metadata(item, {
                'performers': ['New Actor'],
                'tags': ['New Tag'],
                'studio': 'New Studio',
                'poster_url': 'http://stash.local/poster.jpg',
                'background_url': 'http://stash.local/bg.jpg',
            })

        item.edit.assert_not_called()
        item.uploadPoster.assert_not_called()
        item.uploadArt.assert_not_called()
        mock_fetch.assert_not_called()

    def test_preserve_mode_populates_when_plex_fields_empty(self, worker):
        worker.config.preserve_plex_edits = True
        item = _base_plex_item()  # actors=[], genres=[], collections=[], thumb=None, art=None

        with patch.object(worker, '_fetch_stash_image', return_value=b'\xff\xd8\xffimgbytes'):
            worker._update_metadata(item, {
                'performers': ['New Actor'],
                'tags': ['New Tag'],
                'studio': 'New Studio',
                'poster_url': 'http://stash.local/poster.jpg',
                'background_url': 'http://stash.local/bg.jpg',
            })

        assert item.edit.call_count >= 3
        item.uploadPoster.assert_called_once()
        item.uploadArt.assert_called_once()


# =============================================================================
# M17: rating100 sync in _update_metadata
# =============================================================================

class TestM17RatingSync:
    def test_rating100_scales_and_calls_rate(self, worker):
        item = _base_plex_item()
        result = worker._update_metadata(item, {'rating100': 85})

        item.rate.assert_called_once_with(8.5)
        assert 'rating' in result.fields_updated

    def test_rating100_none_does_not_call_rate(self, worker):
        item = _base_plex_item()
        worker._update_metadata(item, {'rating100': None})
        item.rate.assert_not_called()

    def test_rating100_skips_when_already_equal(self, worker):
        item = _base_plex_item()
        item.userRating = 8.0
        worker._update_metadata(item, {'rating100': 80})
        item.rate.assert_not_called()

    def test_rating100_respects_preserve_plex_edits_when_nonzero(self, worker):
        worker.config.preserve_plex_edits = True
        item = _base_plex_item()
        item.userRating = 7.0
        worker._update_metadata(item, {'rating100': 90})
        item.rate.assert_not_called()

    def test_rating100_sets_when_preserve_plex_edits_and_zero_rating(self, worker):
        worker.config.preserve_plex_edits = True
        item = _base_plex_item()
        item.userRating = 0
        worker._update_metadata(item, {'rating100': 90})
        item.rate.assert_called_once_with(9.0)

    def test_rating100_failure_records_warning(self, worker):
        item = _base_plex_item()
        item.rate.side_effect = RuntimeError("rate failed")
        result = worker._update_metadata(item, {'rating100': 75})

        assert any(w.field_name == 'rating' for w in result.warnings)
        assert 'rating' not in result.fields_updated


# =============================================================================
# M18: _hydrate_job_from_stash includes paths { screenshot }
# =============================================================================

class TestM18HydrateScreenshot:
    def test_hydrate_includes_screenshot_urls(self, worker):
        response_payload = {
            'data': {
                'findScene': {
                    'title': 'Hydrated',
                    'details': 'Desc',
                    'date': '2024-01-01',
                    'rating100': 90,
                    'files': [{'path': '/media/scene.mp4'}],
                    'studio': {'name': 'Studio'},
                    'performers': [{'name': 'Alice'}],
                    'tags': [{'name': 'Tag1'}],
                    'paths': {'screenshot': 'http://stash.local:9999/scene/1/screenshot'},
                }
            }
        }
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        mock_resp.read.return_value = json.dumps(response_payload).encode()

        with patch('urllib.request.urlopen', return_value=mock_resp) as mock_open:
            hydrated = worker._hydrate_job_from_stash(1)

        req = mock_open.call_args[0][0]
        sent_query = json.loads(req.data.decode())['query']
        assert 'paths' in sent_query
        assert 'screenshot' in sent_query
        assert hydrated['poster_url'] == 'http://stash.local:9999/scene/1/screenshot'
        assert hydrated['background_url'] == 'http://stash.local:9999/scene/1/screenshot'


# =============================================================================
# L5: _get_caches passes self.data_dir directly
# =============================================================================

class TestL5CacheDataDir:
    def test_get_caches_uses_data_dir_directly(self, worker, tmp_path):
        lib_cache, match_cache = worker._get_caches()

        assert lib_cache._data_dir == str(tmp_path)
        assert match_cache._data_dir == str(tmp_path)
        assert os.path.isdir(os.path.join(str(tmp_path), 'cache'))
        assert os.path.isdir(os.path.join(str(tmp_path), 'match_cache'))
        assert not os.path.exists(os.path.join(str(tmp_path), 'cache', 'cache'))


# =============================================================================
# L6: CircuitBreaker.record_success / record_failure read self.state
# =============================================================================

class TestL6CircuitBreakerStateProperty:
    def test_record_success_transitions_open_to_half_open_after_timeout(self):
        from worker.circuit_breaker import CircuitBreaker, CircuitState

        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, success_threshold=2)
        cb.record_failure()
        assert cb._state == CircuitState.OPEN

        time.sleep(0.08)
        cb.record_success()
        assert cb._state == CircuitState.HALF_OPEN
        assert cb._success_count == 1

    def test_record_failure_transitions_open_to_half_open_and_reopens(self):
        from worker.circuit_breaker import CircuitBreaker, CircuitState

        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, success_threshold=2)
        cb.record_failure()
        first_opened_at = cb._opened_at
        assert cb._state == CircuitState.OPEN

        time.sleep(0.08)
        cb.record_failure()
        assert cb._state == CircuitState.OPEN
        assert cb._opened_at > first_opened_at


class TestPlexListingNarrowsSearch:
    def test_only_libraries_holding_the_file_are_searched(self, worker):
        sections = {name: MagicMock(title=name) for name in ('Scenes', 'Other', 'Extra')}
        mock_client = MagicMock()
        mock_client.server.library.section.side_effect = lambda name: sections[name]
        worker._plex_client = mock_client
        worker.config.plex_libraries = ['Scenes', 'Other', 'Extra']

        searched = []

        def fake_find(section, path, **kwargs):
            searched.append(section.title)
            return 'none', None, []

        job = {'scene_id': 1, 'update_type': 'metadata', 'data': {
            'path': '/media/a.mp4',
            'plex_listing': {'libraries': ['Scenes', 'Other'], 'holding': ['Scenes']},
        }}
        with patch('plex.matcher.find_plex_items_with_confidence', side_effect=fake_find):
            try:
                worker._process_job(job)
            except Exception:
                pass  # nothing found; only the search matters here

        assert searched == ['Scenes', 'Extra']
