"""Tests for reconciliation.plex_first: finding Stash scenes for Plex's files."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plex.inventory import PlexFile, PlexSection
from reconciliation import plex_first
from reconciliation.plex_first import (
    PathIndex,
    collect,
    fetch_scenes,
    index_stash_paths,
    normalize_path,
    stash_roots,
)


class FakeStash:
    """Answers the path-index query (id > last, optional path phrase, sorted
    by id) and the by-ID queries like Stash v0.32, recording every call."""

    def __init__(self, scenes):
        # scenes: {id(int): [paths]}
        self.scenes = dict(sorted(scenes.items()))
        self.calls = []

    def _scene(self, sid):
        return {'id': str(sid), 'title': f'S{sid}',
                'files': [{'path': p} for p in self.scenes[sid]]}

    def call_GQL(self, query, variables=None):
        self.calls.append((query, variables))
        if 'Stash2PlexPathIndex' in query:
            f, p = variables['f'], variables['p']
            assert p['page'] == 1 and p['sort'] == 'id' and p['direction'] == 'ASC'
            after = f['id']['value']
            phrase = f.get('path', {}).get('value', '').strip('"')
            # SQL LIKE: ignores ASCII case, but slashes are literal.
            hits = [sid for sid, paths in self.scenes.items()
                    if sid > after and any(phrase.lower() in x.lower() for x in paths)]
            return {'findScenes': {'scenes': [
                {'id': str(s), 'files': [{'path': x} for x in self.scenes[s]]}
                for s in hits[:p['per_page']]]}}
        if 'ids' in (variables or {}):
            ids = variables['ids']
            if any(int(i) not in self.scenes for i in ids):
                raise RuntimeError('scene not found')
            return {'findScenes': {'scenes': [self._scene(int(i)) for i in ids]}}
        sid = int(variables['id'])
        return {'findScene': self._scene(sid) if sid in self.scenes else None}

    def index_calls(self):
        return [v for q, v in self.calls if 'Stash2PlexPathIndex' in q]


def _pf(path, library='L', key='/library/metadata/1'):
    return PlexFile(library, key, path, {})


def _index(*pairs):
    """PathIndex from (stash path, plex path) pairs."""
    idx = PathIndex()
    for stash_path, plex_path in pairs:
        idx.add(stash_path, _pf(plex_path))
    return idx


class TestNormalizePath:
    def test_posix_keeps_case(self):
        assert normalize_path('/Media/A.mp4') == '/Media/A.mp4'

    def test_windows_and_unc_fold_case_and_slashes(self):
        assert normalize_path(r'C:\Media\A.mp4') == 'c:/media/a.mp4'
        assert normalize_path(r'\\NAS\Share\A.mp4') == '//nas/share/a.mp4'


class TestPathIndex:
    """Ignore case when either side is a Windows path; Linux to Linux is exact."""

    def test_windows_both_sides(self):
        idx = _index((r'D:\Media\Scene.mp4', r'D:\Media\Scene.mp4'))
        assert idx.get(r'd:\media\scene.MP4')
        assert idx.get('D:/Media/Scene.mp4')

    def test_plex_windows_stash_linux(self):
        # Path map D:\Media=>/data: the mapped key is a Linux path, but Plex's is Windows.
        idx = _index(('/data/Scene.mp4', r'D:\Media\Scene.mp4'))
        assert idx.get('/data/scene.mp4')

    def test_plex_linux_stash_windows(self):
        idx = _index((r'S:\Media\Scene.mp4', '/media/Scene.mp4'))
        assert idx.get(r's:\media\SCENE.mp4')

    def test_linux_both_sides_is_exact(self):
        idx = _index(('/data/Scene.mp4', '/media/Scene.mp4'))
        assert idx.get('/data/Scene.mp4')
        assert idx.get('/data/scene.mp4') == []

    def test_entries_from_several_libraries(self):
        idx = PathIndex()
        idx.add('/x/a.mp4', _pf('/x/a.mp4', 'A'))
        idx.add('/x/a.mp4', _pf('/x/a.mp4', 'B'))
        assert [e.library for e in idx.get('/x/a.mp4')] == ['A', 'B']
        assert len(idx) == 1


class TestStashRoots:
    def test_maps_and_drops_nested(self):
        mappings = [('/plex', '/stash')]
        roots = stash_roots(['/plex/a', '/plex/a/b', '/other', '/plex/ab'], mappings)
        assert roots == ['/other', '/stash/a', '/stash/ab']

    def test_no_locations_means_everything(self):
        assert stash_roots([], []) is None

    def test_unquotable_root_means_everything(self):
        assert stash_roots(['/media/"odd"'], []) is None

    def test_rule_narrower_than_the_library_folder(self):
        mappings = [('/data/media/a', '/stash/a'), ('/data/media/b', '/other/b')]
        roots = stash_roots(['/data/media'], mappings)
        assert sorted(roots) == ['/data/media', '/other/b', '/stash/a']

    def test_file_outside_every_root_means_everything(self):
        wanted = _index(('/elsewhere/x.mp4', '/data/media/x.mp4'))
        assert stash_roots(['/data/media'], [], wanted) is None

    def test_windows_roots_compare_ignoring_case(self):
        wanted = _index((r'D:\Media\Sub\x.mp4', r'D:\Media\Sub\x.mp4'))
        assert stash_roots([r'd:\media', r'D:\MEDIA\sub'], [], wanted) == ['d:/media']


class TestIndexStashPaths:
    def test_keyset_pages_and_exact_match(self):
        scenes = {i: [f'/data/s{i}.mp4'] for i in range(1, 8)}
        scenes[8] = ['/data/other/s8.mp4', '/data/s9.mp4']  # a merged scene: any file counts
        stash = FakeStash(scenes)
        wanted = _index(*[(p, p) for p in ('/data/s2.mp4', '/data/s7.mp4', '/data/s9.mp4', '/data/gone.mp4')])

        found = index_stash_paths(stash, wanted, ['/data'], page_size=3)

        assert found == {'/data/s2.mp4': '2', '/data/s7.mp4': '7', '/data/s9.mp4': '8'}
        calls = stash.index_calls()
        assert [c['f']['id']['value'] for c in calls] == [0, 3, 6]
        assert all(c['f']['path'] == {'value': '"/data"', 'modifier': 'INCLUDES'} for c in calls)
        assert all(c['p']['per_page'] == 3 for c in calls)

    def test_no_roots_searches_everything(self):
        stash = FakeStash({1: ['/x/a.mp4']})
        assert index_stash_paths(stash, _index(('/x/a.mp4', '/x/a.mp4')), None) == {'/x/a.mp4': '1'}
        assert 'path' not in stash.index_calls()[0]['f']

    def test_each_root_searched(self):
        stash = FakeStash({1: ['/a/1.mp4'], 2: ['/b/2.mp4']})
        found = index_stash_paths(stash, _index(('/a/1.mp4', '/a/1.mp4'), ('/b/2.mp4', '/b/2.mp4')), ['/a', '/b'])
        assert found == {'/a/1.mp4': '1', '/b/2.mp4': '2'}

    def test_windows_stash_gets_a_backslash_folder_filter(self):
        stash = FakeStash({1: [r'D:\Media\Clip.mp4']})
        wanted = _index((r'd:\media\clip.mp4', r'D:\Media\Clip.mp4'))
        found = index_stash_paths(stash, wanted, ['d:/media'], backslashes=True)
        assert found == {'d:/media/clip.mp4': '1'}
        assert stash.index_calls()[0]['f']['path']['value'] == '"d:\\media"'

    def test_forward_slash_filter_misses_a_windows_stash(self):
        # Why the separator matters: the same search with '/' finds nothing.
        stash = FakeStash({1: [r'D:\Media\Clip.mp4']})
        wanted = _index((r'd:\media\clip.mp4', r'D:\Media\Clip.mp4'))
        assert index_stash_paths(stash, wanted, ['d:/media']) == {}


class TestFetchScenes:
    def test_chunks(self):
        stash = FakeStash({i: [f'/d/{i}'] for i in range(1, 6)})
        scenes = fetch_scenes(stash, ['1', '2', '3', '4', '5'], 'id', chunk_size=2)
        assert [s['id'] for s in scenes] == ['1', '2', '3', '4', '5']
        assert [len(v['ids']) for _, v in stash.calls] == [2, 2, 1]
        assert all(v['filter'] == {'per_page': len(v['ids']), 'page': 1} for _, v in stash.calls)

    def test_missing_scene_falls_back_to_one_by_one(self):
        stash = FakeStash({1: ['/d/1'], 3: ['/d/3']})
        scenes = fetch_scenes(stash, ['1', '2', '3'], 'id')
        assert [s['id'] for s in scenes] == ['1', '3']


def _config(**kw):
    base = dict(plex_url='http://plex:32400', plex_token='tok', plex_libraries=[],
                plex_unmatched_path_map=None, plex_read_timeout=30.0)
    base.update(kw)
    return SimpleNamespace(**base)


class TestCollect:
    def _run(self, config, stash, sections, files, unmatched_only=False):
        with patch('plex.inventory.list_sections', return_value=sections) as ls, \
             patch('plex.inventory.iter_files', return_value=iter(files)) as it:
            result = collect(config, stash, 'id title files { path }', unmatched_only=unmatched_only)
        return result, ls, it

    def test_finds_scenes_through_the_path_map(self):
        stash = FakeStash({1: ['/stash/a.mp4'], 2: ['/stash/b.mp4'], 3: ['/elsewhere/c.mp4']})
        sections = [PlexSection('1', 'Scenes', 'movie', ['/plex'])]
        files = [PlexFile('Scenes', '/library/metadata/10', '/plex/a.mp4', {}),
                 PlexFile('Scenes', '/library/metadata/11', '/plex/b.mp4', {'studio': 'S'}),
                 PlexFile('Scenes', '/library/metadata/12', '/plex/new.mp4', {})]
        config = _config(plex_unmatched_path_map='/plex=>/stash', plex_libraries=['Scenes'])

        result, ls, it = self._run(config, stash, sections, files, unmatched_only=True)

        assert sorted(s['id'] for s in result.scenes) == ['1', '2']
        assert result.plex_file_count == 3
        assert result.not_in_stash == 1
        assert result.libraries == ['Scenes']
        assert result.plex_files.get('/stash/b.mp4')[0].key == '/library/metadata/11'
        assert ls.call_args.kwargs['names'] == ['Scenes']
        assert it.call_args.kwargs['unmatched_only'] is True
        # Searched only under the library's folder, mapped to Stash's view.
        assert {c['f'].get('path', {}).get('value') for c in stash.index_calls()} == {None, '"/stash"'}

    def test_library_without_folders_searches_all(self):
        stash = FakeStash({1: ['/x/a.mp4']})
        sections = [PlexSection('1', 'A', 'movie', ['/x']), PlexSection('2', 'B', 'movie', [])]
        files = [PlexFile('A', '/library/metadata/1', '/x/a.mp4', {})]
        result, _, _ = self._run(_config(), stash, sections, files)
        assert [s['id'] for s in result.scenes] == ['1']
        assert all('path' not in c['f'] for c in stash.index_calls())

    def test_no_sections(self):
        stash = FakeStash({})
        result, _, it = self._run(_config(), stash, [], [])
        assert result.scenes == [] and stash.calls == []
        it.assert_not_called()

    def test_nothing_found_warns_about_path_map(self):
        stash = FakeStash({1: ['/stash/a.mp4']})
        sections = [PlexSection('1', 'A', 'movie', [])]
        files = [PlexFile('A', '/library/metadata/1', '/plex/a.mp4', {})]
        with patch.object(plex_first, 'log_warn') as warn:
            result, _, _ = self._run(_config(), stash, sections, files)
        assert result.scenes == [] and result.not_in_stash == 1
        assert 'plex_unmatched_path_map' in warn.call_args.args[0]

    def test_same_file_in_two_libraries(self):
        stash = FakeStash({1: ['/x/a.mp4']})
        sections = [PlexSection('1', 'A', 'movie', ['/x']), PlexSection('2', 'B', 'movie', ['/x'])]
        files = [PlexFile('A', '/library/metadata/1', '/x/a.mp4', {}),
                 PlexFile('B', '/library/metadata/2', '/x/a.mp4', {})]
        result, _, _ = self._run(_config(), stash, sections, files)
        assert [s['id'] for s in result.scenes] == ['1']
        assert [e.library for e in result.plex_files.get('/x/a.mp4')] == ['A', 'B']
        # One call to learn Stash's separator, then the duplicate folder searched once.
        assert len([c for c in stash.index_calls() if 'path' in c['f']]) == 1


def test_collect_libraries_override_the_setting():
    stash = FakeStash({})
    with patch('plex.inventory.list_sections', return_value=[]) as ls:
        collect(_config(plex_libraries=['A', 'B']), stash, 'id', libraries=['C'])
    assert ls.call_args.kwargs['names'] == ['C']


class TestCollectFallbacks:
    def _run(self, config, stash, sections, files):
        with patch('plex.inventory.list_sections', return_value=sections), \
             patch('plex.inventory.iter_files', return_value=iter(files)):
            return collect(config, stash, 'id title files { path }')

    def test_windows_stash_found_under_its_library_folder(self):
        stash = FakeStash({1: [r'D:\Media\A.mp4'], 2: [r'E:\Other\B.mp4']})
        sections = [PlexSection('1', 'Scenes', 'movie', [r'D:\Media'])]
        files = [PlexFile('Scenes', '/library/metadata/1', r'D:\Media\A.mp4', {})]
        result = self._run(_config(), stash, sections, files)
        assert [s['id'] for s in result.scenes] == ['1']
        filters = [c['f']['path']['value'] for c in stash.index_calls() if 'path' in c['f']]
        assert filters == ['"D:\\Media"']

    def test_plex_on_windows_stash_on_linux(self):
        stash = FakeStash({1: ['/data/Studio/A.mp4']})
        sections = [PlexSection('1', 'Scenes', 'movie', [r'D:\Media'])]
        files = [PlexFile('Scenes', '/library/metadata/1', r'D:\Media\studio\a.mp4', {})]
        result = self._run(_config(plex_unmatched_path_map=r'd:\media=>/data'), stash, sections, files)
        assert [s['id'] for s in result.scenes] == ['1']

    def test_nothing_under_the_folders_retries_all_of_stash(self):
        # A folder filter that finds nothing (e.g. the library folder is a
        # symlink Stash sees by another name) falls back to a full search.
        stash = FakeStash({1: ['/real/A.mp4']})
        sections = [PlexSection('1', 'Scenes', 'movie', ['/real-link'])]
        files = [PlexFile('Scenes', '/library/metadata/1', '/real/A.mp4', {})]
        with patch.object(plex_first, 'stash_roots', return_value=['/real-link']):
            result = self._run(_config(), stash, sections, files)
        assert [s['id'] for s in result.scenes] == ['1']
        assert 'path' not in stash.index_calls()[-1]['f']

    def test_narrow_rules_find_files_under_both(self):
        stash = FakeStash({1: ['/stash/a/x.mp4'], 2: ['/other/b/y.mp4']})
        sections = [PlexSection('1', 'Scenes', 'movie', ['/data/media'])]
        files = [PlexFile('Scenes', '/library/metadata/1', '/data/media/a/x.mp4', {}),
                 PlexFile('Scenes', '/library/metadata/2', '/data/media/b/y.mp4', {})]
        config = _config(plex_unmatched_path_map='/data/media/a=>/stash/a; /data/media/b=>/other/b')
        result = self._run(config, stash, sections, files)
        assert sorted(s['id'] for s in result.scenes) == ['1', '2']
        assert result.not_in_stash == 0
