"""
Tests for full-path matching.

Covers:
- shared_lib.prefix_path_map.stash_to_plex_candidates (every mapping applies)
- plex.matcher full-path narrowing of filename matches
- worker.processor updating every library copy of the same file
"""

from unittest.mock import MagicMock, patch

import pytest

from plex.exceptions import PlexNotFound
from plex.matcher import (
    MatchConfidence,
    expected_plex_paths,
    find_plex_items_with_confidence,
    item_matches_path,
)
from shared_lib.prefix_path_map import parse_prefix_mappings, stash_to_plex_candidates


def make_item(file_path, key=None, title="Scene"):
    item = MagicMock()
    item.title = title
    item.key = key or f"/library/metadata/{abs(hash(file_path)) % 100000}"
    part = MagicMock()
    part.file = file_path
    media = MagicMock()
    media.parts = [part]
    item.media = [media]
    return item


def make_library(search_results=None, all_items=None, title="Movies"):
    library = MagicMock()
    library.title = title
    library.search.return_value = search_results or []
    library.all.return_value = all_items or []
    return library


# =============================================================================
# stash_to_plex_candidates
# =============================================================================

class TestStashToPlexCandidates:

    def test_no_mappings_returns_original(self):
        assert stash_to_plex_candidates('/data/a/b.mp4', []) == ['/data/a/b.mp4']

    def test_every_matching_mapping_applies(self):
        # One pooled Stash prefix seen by Plex under two disks
        mappings = parse_prefix_mappings('/mnt/disk1=>/data; /mnt/disk2=>/data; /mnt/other=>/elsewhere')
        result = stash_to_plex_candidates('/data/site/scene.mp4', mappings)
        assert result == ['/data/site/scene.mp4', '/mnt/disk1/site/scene.mp4', '/mnt/disk2/site/scene.mp4']

    def test_backslashes_normalized_and_no_duplicates(self):
        mappings = parse_prefix_mappings('/plex=>/stash; /plex=>/stash')
        assert stash_to_plex_candidates('\\stash\\x.mp4', mappings) == ['/stash/x.mp4', '/plex/x.mp4']


class TestExpectedPathsAndItemMatch:

    def test_expected_paths_are_casefolded(self):
        expected = expected_plex_paths('/Data/Site/Scene.MP4', parse_prefix_mappings('/mnt/X=>/Data'))
        assert expected == {'/data/site/scene.mp4', '/mnt/x/site/scene.mp4'}

    def test_item_matches_any_part(self):
        item = make_item('/mnt/x/site/other.mp4')
        second = MagicMock()
        second.file = 'C:\\Media\\Site\\Scene.mp4'
        item.media[0].parts.append(second)
        assert item_matches_path(item, {'c:/media/site/scene.mp4'})
        assert not item_matches_path(item, {'/nowhere.mp4'})

    def test_item_without_media_does_not_match(self):
        item = MagicMock()
        item.media = None
        assert not item_matches_path(item, {'/a.mp4'})

    def test_broken_item_does_not_raise(self):
        item = MagicMock()
        type(item).media = property(lambda self: (_ for _ in ()).throw(RuntimeError('boom')))
        assert not item_matches_path(item, {'/a.mp4'})


# =============================================================================
# find_plex_items_with_confidence
# =============================================================================

class TestMatcherFullPath:

    def test_exact_path_wins_among_same_named_files(self):
        wrong = make_item('/media/other/scene.mp4')
        right = make_item('/media/site/scene.mp4')
        library = make_library(search_results=[wrong, right])
        confidence, item, candidates = find_plex_items_with_confidence(library, '/media/site/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is right
        assert candidates == [right]
        library.all.assert_not_called()

    def test_mapping_translates_stash_path(self):
        wrong = make_item('/mnt/disk1/other/scene.mp4')
        right = make_item('/mnt/disk2/site/scene.mp4')
        library = make_library(search_results=[wrong, right])
        mappings = parse_prefix_mappings('/mnt/disk1=>/data; /mnt/disk2=>/data')
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/site/scene.mp4', path_mappings=mappings)
        assert confidence == MatchConfidence.HIGH
        assert item is right

    def test_title_search_wrong_file_triggers_scan_when_mapped(self):
        """Title search found only a same-named file elsewhere: scan for the exact path."""
        wrong = make_item('/mnt/p/other/scene.mp4')
        right = make_item('/mnt/p/site/scene.mp4')
        library = make_library(search_results=[wrong], all_items=[wrong, right])
        mappings = parse_prefix_mappings('/mnt/p=>/data')
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/site/scene.mp4', path_mappings=mappings)
        assert confidence == MatchConfidence.HIGH
        assert item is right
        library.all.assert_called_once()

    def test_single_filename_match_without_mapping_is_unchanged(self):
        """No mapping and one filename match: previous behaviour, no extra scan."""
        only = make_item('/plex/side/scene.mp4')
        library = make_library(search_results=[only])
        confidence, item, _ = find_plex_items_with_confidence(library, '/stash/side/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is only
        library.all.assert_not_called()

    def test_mapping_but_no_exact_match_falls_back_to_filename(self):
        only = make_item('/plex/somewhere/scene.mp4')
        library = make_library(search_results=[only], all_items=[only])
        mappings = parse_prefix_mappings('/mnt/p=>/data')
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/site/scene.mp4', path_mappings=mappings)
        assert confidence == MatchConfidence.HIGH
        assert item is only

    def test_ambiguous_without_exact_stays_low(self):
        a = make_item('/x/one/scene.mp4')
        b = make_item('/x/two/scene.mp4')
        library = make_library(search_results=[a, b], all_items=[a, b])
        confidence, item, candidates = find_plex_items_with_confidence(library, '/stash/three/scene.mp4')
        assert confidence == MatchConfidence.LOW
        assert item is None
        assert len(candidates) == 2

    def test_ambiguous_title_matches_scan_finds_exact(self):
        a = make_item('/x/one/scene.mp4')
        b = make_item('/x/two/scene.mp4')
        right = make_item('/x/three/scene.mp4')
        library = make_library(search_results=[a, b], all_items=[a, b, right])
        confidence, item, _ = find_plex_items_with_confidence(library, '/x/three/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is right

    def test_exact_match_after_fallback_scan_with_cached_items(self):
        wrong = make_item('/x/a/scene.mp4', key='/library/metadata/1')
        right = make_item('/x/b/scene.mp4', key='/library/metadata/2')
        library = make_library(search_results=[])
        library.fetchItem.side_effect = lambda key: {'/library/metadata/1': wrong, '/library/metadata/2': right}[key]
        library_cache = MagicMock()
        library_cache.get_search_results.return_value = None
        library_cache.get_library_items.return_value = [
            {'key': '/library/metadata/1', 'title': 'a', 'file_paths': ['/x/a/scene.mp4']},
            {'key': '/library/metadata/2', 'title': 'b', 'file_paths': ['/x/b/scene.mp4']},
        ]
        confidence, item, _ = find_plex_items_with_confidence(
            library, '/x/b/scene.mp4', library_cache=library_cache)
        assert confidence == MatchConfidence.HIGH
        assert item is right
        library.all.assert_not_called()

    def test_not_found_still_raises(self):
        library = make_library()
        with pytest.raises(PlexNotFound):
            find_plex_items_with_confidence(library, '/x/missing.mp4', path_mappings=parse_prefix_mappings('/a=>/b'))

    def test_debug_logging_paths(self):
        wrong = make_item('/mnt/p/other/scene.mp4')
        right = make_item('/mnt/p/site/scene.mp4')
        library = make_library(search_results=[wrong], all_items=[wrong, right])
        confidence, item, _ = find_plex_items_with_confidence(
            library, '/data/site/scene.mp4', path_mappings=parse_prefix_mappings('/mnt/p=>/data'), debug_logging=True)
        assert item is right
        only = make_item('/plex/elsewhere/scene.mp4')
        library2 = make_library(search_results=[only], all_items=[only])
        confidence, item, _ = find_plex_items_with_confidence(
            library2, '/data/site/scene.mp4', path_mappings=parse_prefix_mappings('/mnt/p=>/data'), debug_logging=True)
        assert item is only


# =============================================================================
# Processor: same file in several libraries
# =============================================================================

@pytest.fixture
def worker(mock_queue_manager, mock_dlq, mock_config, tmp_path):
    from worker.processor import SyncWorker
    mock_config.plex_connect_timeout = 10.0
    mock_config.plex_read_timeout = 30.0
    mock_config.preserve_plex_edits = False
    mock_config.strict_matching = True
    mock_config.dlq_retention_days = 30
    mock_config.skip_not_found = False
    mock_config.plex_libraries = ['Lib A', 'Lib B']
    mock_config.plex_unmatched_path_map = '/mnt/p=>/data'
    w = SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq, config=mock_config, data_dir=str(tmp_path))
    yield w
    w.close()


def _client_with_sections(*titles):
    sections = {}
    for t in titles:
        s = MagicMock()
        s.title = t
        sections[t] = s
    client = MagicMock()
    client.server.library.section.side_effect = lambda name: sections[name]
    return client, sections


class TestProcessorMultiLibrary:

    def _job(self):
        return {'scene_id': 7, 'update_type': 'metadata', 'data': {'path': '/data/site/scene.mp4'}, 'job_id': 1}

    def test_same_file_in_two_libraries_updates_both(self, worker):
        client, sections = _client_with_sections('Lib A', 'Lib B')
        worker._plex_client = client
        in_a = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/10')
        in_b = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/20')
        by_section = {'Lib A': in_a, 'Lib B': in_b}

        def fake_find(section, path, **kwargs):
            assert kwargs['path_mappings'] == [('/mnt/p', '/data')]
            item = by_section[section.title]
            return (MatchConfidence.HIGH, item, [item])

        with patch('plex.matcher.find_plex_items_with_confidence', side_effect=fake_find), \
             patch.object(worker, '_update_metadata') as update:
            assert worker._process_job(self._job()) == 'high'
        assert [c.args[0] for c in update.call_args_list] == [in_a, in_b]

    def test_exact_copy_preferred_over_same_name_in_other_library(self, worker):
        client, sections = _client_with_sections('Lib A', 'Lib B')
        worker._plex_client = client
        exact = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/10')
        other = make_item('/mnt/p/elsewhere/scene.mp4', key='/library/metadata/20')
        by_section = {'Lib A': exact, 'Lib B': other}
        with patch('plex.matcher.find_plex_items_with_confidence',
                   side_effect=lambda s, p, **k: (MatchConfidence.HIGH, by_section[s.title], [by_section[s.title]])), \
             patch.object(worker, '_update_metadata') as update:
            assert worker._process_job(self._job()) == 'high'
        update.assert_called_once()
        assert update.call_args.args[0] is exact

    def test_no_exact_copies_keeps_strict_skip(self, worker):
        from worker.processor import PermanentError
        client, sections = _client_with_sections('Lib A', 'Lib B')
        worker._plex_client = client
        a = make_item('/mnt/p/one/scene.mp4', key='/library/metadata/10')
        b = make_item('/mnt/p/two/scene.mp4', key='/library/metadata/20')
        by_section = {'Lib A': a, 'Lib B': b}
        with patch('plex.matcher.find_plex_items_with_confidence',
                   side_effect=lambda s, p, **k: (MatchConfidence.HIGH, by_section[s.title], [by_section[s.title]])), \
             patch.object(worker, '_update_metadata') as update:
            with pytest.raises(PermanentError):
                worker._process_job(self._job())
        update.assert_not_called()

    def test_match_cache_written_for_each_library(self, worker):
        client, sections = _client_with_sections('Lib A', 'Lib B')
        worker._plex_client = client
        in_a = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/10')
        in_b = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/20')
        by_section = {'Lib A': in_a, 'Lib B': in_b}
        match_cache = MagicMock()
        with patch('plex.matcher.find_plex_items_with_confidence',
                   side_effect=lambda s, p, **k: (MatchConfidence.HIGH, by_section[s.title], [by_section[s.title]])), \
             patch.object(worker, '_update_metadata'), \
             patch.object(worker, '_get_caches', return_value=(None, match_cache)):
            worker._process_job(self._job())
        written = sorted(c.args for c in match_cache.set_match.call_args_list)
        assert written == [('Lib A', '/data/site/scene.mp4', '/library/metadata/10'),
                           ('Lib B', '/data/site/scene.mp4', '/library/metadata/20')]


# =============================================================================
# full_path_matching setting
# =============================================================================

class TestFullPathMatchingSetting:

    def test_defaults_to_true(self):
        from validation.config import Stash2PlexConfig
        cfg = Stash2PlexConfig(plex_url='http://plex:32400', plex_token='test-token-12345')
        assert cfg.full_path_matching is True

    @pytest.mark.parametrize('raw, expected', [('false', False), ('true', True), (False, False)])
    def test_accepts_stash_boolean_values(self, raw, expected):
        from validation.config import Stash2PlexConfig
        cfg = Stash2PlexConfig(plex_url='http://plex:32400', plex_token='test-token-12345', full_path_matching=raw)
        assert cfg.full_path_matching is expected

    def test_matcher_disabled_keeps_filename_behaviour(self):
        wrong = make_item('/media/other/scene.mp4')
        right = make_item('/media/site/scene.mp4')
        library = make_library(search_results=[wrong, right])
        confidence, item, candidates = find_plex_items_with_confidence(
            library, '/media/site/scene.mp4', full_path_matching=False)
        assert confidence == MatchConfidence.LOW
        assert item is None
        assert len(candidates) == 2
        library.all.assert_not_called()

    def test_processor_disabled_keeps_strict_skip(self, worker):
        from worker.processor import PermanentError
        worker.config.full_path_matching = False
        client, sections = _client_with_sections('Lib A', 'Lib B')
        worker._plex_client = client
        in_a = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/10')
        in_b = make_item('/mnt/p/site/scene.mp4', key='/library/metadata/20')
        by_section = {'Lib A': in_a, 'Lib B': in_b}

        def fake_find(section, path, **kwargs):
            assert kwargs['full_path_matching'] is False
            item = by_section[section.title]
            return (MatchConfidence.HIGH, item, [item])

        job = {'scene_id': 7, 'update_type': 'metadata', 'data': {'path': '/data/site/scene.mp4'}, 'job_id': 1}
        with patch('plex.matcher.find_plex_items_with_confidence', side_effect=fake_find), \
             patch.object(worker, '_update_metadata') as update:
            with pytest.raises(PermanentError):
                worker._process_job(job)
        update.assert_not_called()
