"""
Plex matches tag and performer names case-insensitively, server-wide, and
hands dates back as datetimes. These checks must not warn about writes
that did take.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from validation.config import Stash2PlexConfig
from validation.errors import PartialSyncResult
from worker.processor import SyncWorker


@pytest.fixture
def worker(mock_queue_manager, mock_dlq, tmp_path):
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


def _tags(*names):
    return [SimpleNamespace(tag=n) for n in names]


def _item(genres=(), actors=()):
    item = MagicMock()
    item.genres = _tags(*genres)
    item.actors = _tags(*actors)
    return item


class TestReleaseDateCheck:
    def test_datetime_matching_the_date_sent_is_not_an_issue(self, worker):
        item = MagicMock()
        item.originallyAvailableAt = datetime(2024, 3, 16)
        assert worker._validate_edit_result(
            item, {'originallyAvailableAt.value': '2024-03-16'}) == []

    def test_a_different_date_is_still_an_issue(self, worker):
        item = MagicMock()
        item.originallyAvailableAt = datetime(2024, 3, 17)
        issues = worker._validate_edit_result(
            item, {'originallyAvailableAt.value': '2024-03-16'})
        assert len(issues) == 1 and 'originallyAvailableAt' in issues[0]

    def test_a_missing_date_is_still_an_issue(self, worker):
        item = MagicMock()
        item.originallyAvailableAt = None
        assert worker._validate_edit_result(
            item, {'originallyAvailableAt.value': '2024-03-16'})


class TestVerifyIgnoresCase:
    def test_name_kept_in_plex_spelling_counts_as_present(self, worker):
        item = _item(genres=['Pool party'])
        result = PartialSyncResult()
        with patch('worker.processor.log_warn') as warn:
            worker._verify_field_write(item, result, 'tags', 'genres', ['Pool Party'], 'ok')
        warn.assert_not_called()
        assert 'tags' in result.fields_updated
        assert not result.warnings

    def test_a_missing_name_still_warns(self, worker):
        item = _item(genres=['Anal'])
        result = PartialSyncResult()
        with patch('worker.processor.log_warn') as warn:
            worker._verify_field_write(item, result, 'tags', 'genres', ['Pool Party'], 'ok')
        warn.assert_called_once()
        assert result.warnings


class TestTagsIgnoreCase:
    def test_same_tags_in_other_case_need_no_write(self, worker):
        item = _item(genres=['Pool party', 'Anal'])
        pending = []
        changed = worker._sync_tags(
            item, {'tags': ['Pool Party', 'anal']}, PartialSyncResult(), False, pending)
        assert changed is False
        item.edit.assert_not_called()
        assert pending == []

    def test_only_new_tags_are_verified_and_none_removed(self, worker):
        item = _item(genres=['Pool party'])
        pending = []
        worker._sync_tags(
            item, {'tags': ['Pool Party', 'Outdoor']}, PartialSyncResult(), False, pending)
        edits = item.edit.call_args.kwargs
        assert 'genre[].tag.tag-' not in edits
        assert pending[0]['expected'] == ['Outdoor']

    def test_duplicate_tags_in_other_case_are_sent_once(self, worker):
        item = _item()
        worker._sync_tags(
            item, {'tags': ['Outdoor', 'outdoor', 'Anal']}, PartialSyncResult(), False, [])
        edits = item.edit.call_args.kwargs
        names = [v for k, v in edits.items() if k.startswith('genre[') and k.endswith('.tag.tag')]
        assert names == ['Outdoor', 'Anal']


class TestPerformersIgnoreCase:
    def test_same_performers_in_other_case_need_no_write(self, worker):
        item = _item(actors=['Jane Doe'])
        pending = []
        changed = worker._sync_performers(
            item, {'performers': ['jane doe']}, PartialSyncResult(), False, pending)
        assert changed is False
        item.edit.assert_not_called()

    def test_a_case_variant_is_not_removed(self, worker):
        item = _item(actors=['Jane Doe'])
        pending = []
        worker._sync_performers(
            item, {'performers': ['JANE DOE', 'Mary Major']}, PartialSyncResult(), False, pending)
        edits = item.edit.call_args.kwargs
        assert 'actor[].tag.tag-' not in edits
        assert pending[0]['expected'] == ['Mary Major']
