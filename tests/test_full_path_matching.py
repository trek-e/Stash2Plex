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
        assert result == ['/mnt/disk1/site/scene.mp4', '/mnt/disk2/site/scene.mp4']

    def test_untranslated_path_only_when_no_mapping_applies(self):
        mappings = parse_prefix_mappings('/mnt/p=>/data')
        assert stash_to_plex_candidates('/data/x.mp4', mappings) == ['/mnt/p/x.mp4']
        assert stash_to_plex_candidates('/other/x.mp4', mappings) == ['/other/x.mp4']

    def test_linux_prefix_matches_exactly_on_a_boundary(self):
        mappings = parse_prefix_mappings('/mnt/Media=>/Data')
        assert stash_to_plex_candidates('/Data/Site/x.mp4', mappings) == ['/mnt/Media/Site/x.mp4']
        # Linux paths differing in case are different folders.
        assert stash_to_plex_candidates('/data/Site/x.mp4', mappings) == ['/data/Site/x.mp4']
        assert stash_to_plex_candidates('/Database/x.mp4', mappings) == ['/Database/x.mp4']

    def test_windows_prefix_matches_ignoring_case(self):
        mappings = parse_prefix_mappings('/mnt/media=>D:\\Media')
        assert stash_to_plex_candidates('d:\\media\\Site\\x.mp4', mappings) == ['/mnt/media/Site/x.mp4']

    def test_empty_stash_prefix_is_ignored(self):
        assert stash_to_plex_candidates('/data/x.mp4', [('/mnt/p', '')]) == ['/data/x.mp4']

    def test_backslashes_normalized_and_no_duplicates(self):
        mappings = parse_prefix_mappings('/plex=>/stash; /plex=>/stash')
        assert stash_to_plex_candidates('\\stash\\x.mp4', mappings) == ['/plex/x.mp4']


class TestExpectedPathsAndItemMatch:

    def test_linux_to_linux_is_exact(self):
        expected = expected_plex_paths('/Data/Site/Scene.MP4', parse_prefix_mappings('/mnt/X=>/Data'))
        assert expected == {'/mnt/X/Site/Scene.MP4'}
        assert '/mnt/X/Site/Scene.MP4' in expected
        assert '/mnt/x/site/scene.mp4' not in expected

    def test_plex_on_windows_ignores_case(self):
        from plex.matcher import _normalize_path
        expected = expected_plex_paths('/data/Site/Scene.mp4', parse_prefix_mappings('D:\\Media=>/data'))
        assert _normalize_path('d:\\MEDIA\\site\\scene.MP4') in expected

    def test_stash_on_windows_ignores_case(self):
        from plex.matcher import _normalize_path
        expected = expected_plex_paths('S:\\Media\\Site\\Scene.mp4', parse_prefix_mappings('/media=>S:\\Media'))
        assert _normalize_path('/media/site/scene.MP4') in expected

    def test_windows_both_sides_ignores_case(self):
        from plex.matcher import _normalize_path
        expected = expected_plex_paths('D:\\Media\\Scene.mp4')
        assert _normalize_path('d:/media/SCENE.mp4') in expected

    def test_doubled_slashes_collapse_but_unc_prefix_stays(self):
        from plex.matcher import _normalize_path, _first_segment
        assert _normalize_path('/data//site///x.mp4') == '/data/site/x.mp4'
        assert _normalize_path('\\\\NAS\\share\\x.mp4') == '//nas/share/x.mp4'
        assert _first_segment('//nas/share/x.mp4') == 'nas'
        assert _first_segment('c:/media/x.mp4') == 'c:'

    def test_paths_comparable_by_first_segment(self):
        from plex.matcher import paths_comparable
        assert paths_comparable(['/data/other/x.mp4'], {'/data/site/x.mp4'})
        assert not paths_comparable(['/media/site/x.mp4'], {'/data/site/x.mp4'})
        assert not paths_comparable([], {'/data/site/x.mp4'})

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

    def test_single_filename_match_in_another_tree_is_unchanged(self):
        """Plex and Stash paths under different roots, no map: filename match, no scan."""
        only = make_item('/plex/side/scene.mp4')
        library = make_library(search_results=[only])
        confidence, item, _ = find_plex_items_with_confidence(library, '/stash/side/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is only
        library.all.assert_not_called()

    def test_mapping_to_a_tree_plex_does_not_use_falls_back_without_scanning(self):
        only = make_item('/plex/somewhere/scene.mp4')
        library = make_library(search_results=[only], all_items=[only])
        mappings = parse_prefix_mappings('/mnt/p=>/data')
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/site/scene.mp4', path_mappings=mappings)
        assert confidence == MatchConfidence.HIGH
        assert item is only
        library.all.assert_not_called()

    def test_same_tree_without_mapping_wrong_folder_hit_finds_exact(self):
        """The case full-path matching exists for: title search found only the wrong folder."""
        wrong = make_item('/data/a/scene.mp4')
        right = make_item('/data/b/scene.mp4')
        library = make_library(search_results=[wrong], all_items=[wrong, right])
        confidence, item, candidates = find_plex_items_with_confidence(library, '/data/b/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is right and candidates == [right]
        library.all.assert_called_once()

    def test_same_tree_no_exact_anywhere_falls_back_to_filename(self):
        only = make_item('/data/a/scene.mp4')
        library = make_library(search_results=[only], all_items=[only])
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4')
        assert confidence == MatchConfidence.HIGH
        assert item is only
        library.all.assert_called_once()

    def test_several_exact_among_candidates_narrow_to_them(self):
        a = make_item('/mnt/d1/site/scene.mp4')
        b = make_item('/mnt/d2/site/scene.mp4')
        other = make_item('/mnt/d1/other/scene.mp4')
        library = make_library(search_results=[a, other, b])
        mappings = parse_prefix_mappings('/mnt/d1=>/data; /mnt/d2=>/data')
        confidence, item, candidates = find_plex_items_with_confidence(
            library, '/data/site/scene.mp4', path_mappings=mappings)
        assert confidence == MatchConfidence.LOW and item is None
        assert candidates == [a, b]

    def test_no_second_full_scan_after_fallback_scan(self):
        a = make_item('/data/a/scene.mp4')
        b = make_item('/data/b/scene.mp4')
        library = make_library(search_results=[], all_items=[a, b])
        confidence, _, _ = find_plex_items_with_confidence(library, '/data/c/scene.mp4')
        assert confidence == MatchConfidence.LOW
        library.all.assert_called_once()

    def test_cached_rescan_fetches_only_exact_items(self):
        wrong = make_item('/data/a/scene.mp4', key='/library/metadata/1')
        right = make_item('/data/z/scene.mp4', key='/library/metadata/9')
        library = make_library(search_results=[wrong])
        library.fetchItem.side_effect = lambda key: {'/library/metadata/9': right}[key]
        library_cache = MagicMock()
        library_cache.get_search_results.return_value = None
        library_cache.get_library_items.return_value = [
            {'key': f'/library/metadata/{n}', 'title': 's', 'file_paths': [f'/data/{d}/scene.mp4']}
            for n, d in [(1, 'a'), (2, 'b'), (3, 'c'), (9, 'z')]
        ]
        confidence, item, _ = find_plex_items_with_confidence(
            library, '/data/z/scene.mp4', library_cache=library_cache)
        assert item is right
        library.fetchItem.assert_called_once_with('/library/metadata/9')

    def test_exact_scan_failure_falls_back_to_filename(self):
        wrong = make_item('/data/a/scene.mp4')
        library = make_library(search_results=[wrong])
        library.all.side_effect = RuntimeError('plex down')
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4', debug_logging=True)
        assert item is wrong

    def test_cached_rescan_skips_items_that_fail_to_fetch(self):
        wrong = make_item('/data/a/scene.mp4')
        library = make_library(search_results=[wrong])
        library.fetchItem.side_effect = RuntimeError('gone')
        library_cache = MagicMock()
        library_cache.get_search_results.return_value = None
        library_cache.get_library_items.return_value = [
            {'key': '/library/metadata/9', 'title': 's', 'file_paths': ['/data/b/scene.mp4']}]
        _, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4', library_cache=library_cache)
        assert item is wrong


class TestPathMapHint:

    @pytest.fixture(autouse=True)
    def _fresh_hints(self, monkeypatch):
        from plex import matcher
        monkeypatch.setattr(matcher, '_path_map_hints', set())

    @pytest.mark.parametrize('stash, plex, rule', [
        ('/data/Site/Kink/a.mp4', '/mnt/media1/Site/Kink/a.mp4', '/mnt/media1=>/data'),
        ('/data/site/kink/A.mp4', '/mnt/p/Site/Kink/a.mp4', '/mnt/p=>/data'),
        ('/data/x/a.mp4', 'D:\\Media\\x\\a.mp4', 'D:/Media=>/data'),
        ('/data/media/a/f.mp4', '/media/a/f.mp4', '/media=>/data/media'),
        ('/mnt/user/media/Show/S1/f.mp4', '/media/Show/S1/f.mp4', '/media=>/mnt/user/media'),
        ('/media2/Site/x/a.mp4', '/mnt/media2/Site/x/a.mp4', '/mnt/media2=>/media2'),
        ('media/x/a.mp4', '/mnt/media/x/a.mp4', '/mnt/media=>media'),
        ('C:\\Media\\x\\a.mp4', '/mnt/m/x/a.mp4', '/mnt/m=>C:/Media'),
    ])
    def test_suggests_the_differing_prefixes(self, stash, plex, rule):
        from plex.matcher import suggest_path_map
        assert suggest_path_map(stash, plex) == rule

    @pytest.mark.parametrize('stash, plex', [
        ('/data/one/a.mp4', '/mnt/two/a.mp4'),      # only the file name is shared
        ('/data/x/a.mp4', '/data/x/a.mp4'),         # already the same path
        ('/x/a.mp4', '/mnt/x/a.mp4'),               # only the file name left after the prefix
        ('/data/x/a.mp4', '/data/x/b.mp4'),
    ])
    def test_no_suggestion(self, stash, plex):
        from plex.matcher import suggest_path_map
        assert suggest_path_map(stash, plex) is None

    def test_unmapped_paths_log_the_rule_once(self):
        library = make_library(search_results=[make_item('/mnt/p/site/scene.mp4')])
        with patch('plex.matcher.log_info') as info:
            find_plex_items_with_confidence(library, '/data/site/scene.mp4')
            find_plex_items_with_confidence(library, '/data/site/scene.mp4')
        hints = [c.args[0] for c in info.call_args_list if 'Path Map' in c.args[0]]
        assert len(hints) == 1 and "'/mnt/p=>/data'" in hints[0]

    def test_rule_from_the_closest_path_is_used(self):
        library = make_library(search_results=[
            make_item('/mnt/p/other/scene.mp4'), make_item('/mnt/p/site/scene.mp4')])
        with patch('plex.matcher.log_info') as info:
            find_plex_items_with_confidence(library, '/data/site/scene.mp4')
        hints = [c.args[0] for c in info.call_args_list if 'Path Map' in c.args[0]]
        assert len(hints) == 1 and "'/mnt/p=>/data'" in hints[0]

    def test_generic_hint_without_a_shared_folder(self):
        library = make_library(search_results=[make_item('/mnt/p/other/scene.mp4')])
        with patch('plex.matcher.log_info') as info:
            find_plex_items_with_confidence(library, '/data/site/scene.mp4')
        hints = [c.args[0] for c in info.call_args_list if 'Path Map' in c.args[0]]
        assert len(hints) == 1 and "'/data'" in hints[0] and '/plex/prefix=>/stash/prefix' in hints[0]

    def test_hints_are_capped(self):
        from plex import matcher
        with patch('plex.matcher.log_info') as info:
            for n in range(6):
                library = make_library(search_results=[make_item(f'/mnt/p{n}/site/scene.mp4')])
                find_plex_items_with_confidence(library, '/data/site/scene.mp4')
        hints = [c.args[0] for c in info.call_args_list if 'Path Map' in c.args[0]]
        assert len(hints) == matcher._MAX_PATH_MAP_HINTS

    @pytest.mark.parametrize('mapping, flag', [('/mnt/p=>/data', True), ('', False)])
    def test_no_hint_when_paths_compare_or_the_flag_is_off(self, mapping, flag):
        library = make_library(search_results=[make_item('/mnt/p/site/scene.mp4')])
        with patch('plex.matcher.log_info') as info:
            find_plex_items_with_confidence(library, '/data/site/scene.mp4',
                                            path_mappings=parse_prefix_mappings(mapping),
                                            full_path_matching=flag)
        assert not [c for c in info.call_args_list if 'Path Map' in c.args[0]]

    def test_hint_paths_are_obfuscated(self):
        library = make_library(search_results=[make_item('/mnt/p/site/scene.mp4')])
        with patch('plex.matcher.log_info') as info, \
                patch('validation.obfuscation.obfuscate_path', side_effect=lambda p: f'<{p}>'):
            find_plex_items_with_confidence(library, '/data/site/scene.mp4')
        hint = [c.args[0] for c in info.call_args_list if 'Path Map' in c.args[0]][0]
        assert "'</mnt/p>=></data>'" in hint


class TestMatchCacheHitPathCheck:

    def _match_cache(self, key='/library/metadata/1'):
        cache = MagicMock()
        cache.get_match.return_value = key
        return cache

    def test_cached_same_named_file_in_another_folder_is_rematched(self):
        wrong = make_item('/data/a/scene.mp4')
        right = make_item('/data/b/scene.mp4')
        library = make_library(search_results=[right])
        library.fetchItem.return_value = wrong
        cache = self._match_cache()
        confidence, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4', match_cache=cache)
        assert item is right
        cache.invalidate.assert_called_once_with('Movies', '/data/b/scene.mp4')

    def test_cached_item_in_another_tree_is_trusted(self):
        cached = make_item('/media/a/scene.mp4')
        library = make_library()
        library.fetchItem.return_value = cached
        cache = self._match_cache()
        _, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4', match_cache=cache)
        assert item is cached
        cache.invalidate.assert_not_called()

    def test_cached_exact_item_and_disabled_flag_are_trusted(self):
        exact = make_item('/data/b/scene.mp4')
        library = make_library()
        library.fetchItem.return_value = exact
        _, item, _ = find_plex_items_with_confidence(library, '/data/b/scene.mp4', match_cache=self._match_cache())
        assert item is exact

        wrong = make_item('/data/a/scene.mp4')
        library.fetchItem.return_value = wrong
        cache = self._match_cache()
        _, item, _ = find_plex_items_with_confidence(
            library, '/data/b/scene.mp4', match_cache=cache, full_path_matching=False)
        assert item is wrong
        cache.invalidate.assert_not_called()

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


# =============================================================================
# Reconciliation engine: same rules as the worker
# =============================================================================

class TestReconciliationEngine:

    def _engine(self, mock_config, tmp_path, **settings):
        from reconciliation.engine import GapDetectionEngine
        mock_config.debug_logging = False
        mock_config.plex_unmatched_path_map = settings.get('path_map')
        mock_config.full_path_matching = settings.get('full_path_matching', True)
        return GapDetectionEngine(MagicMock(), mock_config, str(tmp_path), queue_manager=None)

    def _run(self, engine, sections, path='/data/b/scene.mp4'):
        metadata, matched = {}, set()
        with patch.object(engine, '_extract_plex_metadata', side_effect=lambda item: {'item': item}):
            engine._process_scene_batch(
                [{'id': '7', 'files': [{'path': path}]}], {}, sections, None, None, metadata, matched)
        return metadata, matched

    def test_exact_copy_in_a_later_library_wins(self, mock_config, tmp_path):
        wrong = make_item('/data/a/scene.mp4')
        right = make_item('/data/b/scene.mp4')
        lib_a = make_library(search_results=[wrong], all_items=[wrong], title='A')
        lib_b = make_library(search_results=[right], title='B')
        metadata, matched = self._run(self._engine(mock_config, tmp_path), {'A': lib_a, 'B': lib_b})
        assert metadata['/data/b/scene.mp4']['item'] is right
        assert matched == {'/data/b/scene.mp4'}

    def test_several_exact_copies_in_one_library_count_as_matched(self, mock_config, tmp_path):
        a = make_item('/mnt/d1/b/scene.mp4')
        b = make_item('/mnt/d2/b/scene.mp4')
        lib = make_library(search_results=[a, b], title='A')
        engine = self._engine(mock_config, tmp_path, path_map='/mnt/d1=>/data; /mnt/d2=>/data')
        metadata, matched = self._run(engine, {'A': lib})
        assert metadata['/data/b/scene.mp4']['item'] is a

    def test_filename_match_used_when_no_exact_copy(self, mock_config, tmp_path):
        only = make_item('/media/a/scene.mp4')
        lib = make_library(search_results=[only], title='A')
        metadata, _ = self._run(self._engine(mock_config, tmp_path), {'A': lib})
        assert metadata['/data/b/scene.mp4']['item'] is only

    def test_settings_reach_the_matcher(self, mock_config, tmp_path):
        engine = self._engine(mock_config, tmp_path, path_map='/mnt/p=>/data', full_path_matching=False)
        with patch('plex.matcher.find_plex_items_with_confidence',
                   side_effect=PlexNotFound('none')) as finder:
            metadata, matched = self._run(engine, {'A': make_library(title='A')})
        assert finder.call_args.kwargs['path_mappings'] == [('/mnt/p', '/data')]
        assert finder.call_args.kwargs['full_path_matching'] is False
        assert metadata == {} and matched == set()

    def test_disabled_flag_takes_first_high_match(self, mock_config, tmp_path):
        wrong = make_item('/data/a/scene.mp4')
        right = make_item('/data/b/scene.mp4')
        lib_a = make_library(search_results=[wrong], title='A')
        lib_b = make_library(search_results=[right], title='B')
        engine = self._engine(mock_config, tmp_path, full_path_matching=False)
        metadata, _ = self._run(engine, {'A': lib_a, 'B': lib_b})
        assert metadata['/data/b/scene.mp4']['item'] is wrong

    def test_matcher_errors_are_skipped(self, mock_config, tmp_path):
        engine = self._engine(mock_config, tmp_path)
        with patch('plex.matcher.find_plex_items_with_confidence', side_effect=RuntimeError('boom')):
            metadata, matched = self._run(engine, {'A': make_library(title='A')})
        assert metadata == {} and matched == set()


class TestSuggestedRulesParse:
    """Every suggested rule must survive the plugin's own parser."""

    @pytest.mark.parametrize('stash, plex', [
        ('/data/media/a/f.mp4', '/media/a/f.mp4'),
        ('/media2/Site/a.mp4', '/mnt/media2/Site/a.mp4'),
        ('/data/Site/Kink/a.mp4', '/mnt/media1/Site/Kink/a.mp4'),
        ('/data/x/a.mp4', 'D:\\Media\\x\\a.mp4'),
        ('/data/x/a.mp4', '/x/a.mp4'),
    ])
    def test_round_trip(self, stash, plex):
        from plex.matcher import suggest_path_map, expected_plex_paths, _normalize_path
        rule = suggest_path_map(stash, plex)
        if rule is None:
            return
        mappings = parse_prefix_mappings(rule)
        assert mappings, rule
        assert _normalize_path(plex) in expected_plex_paths(stash, mappings)

    def test_too_little_shared_gives_no_rule(self):
        from plex.matcher import suggest_path_map
        assert suggest_path_map('/data/x/a.mp4', '/x/a.mp4') is None
