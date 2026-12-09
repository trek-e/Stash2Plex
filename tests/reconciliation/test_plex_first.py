"""Tests for reconciliation.plex_first: finding Stash scenes for Plex's files."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plex.inventory import PlexFile, PlexSection
from reconciliation import plex_first
from reconciliation.plex_first import (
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
            hits = [sid for sid, paths in self.scenes.items()
                    if sid > after and any(phrase in x for x in paths)]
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


class TestNormalizePath:
    def test_posix_keeps_case(self):
        assert normalize_path('/Media/A.mp4') == '/Media/A.mp4'

    def test_windows_and_unc_fold_case_and_slashes(self):
        assert normalize_path(r'C:\Media\A.mp4') == 'c:/media/a.mp4'
        assert normalize_path(r'\\NAS\Share\A.mp4') == '//nas/share/a.mp4'


class TestStashRoots:
    def test_maps_and_drops_nested(self):
        mappings = [('/plex', '/stash')]
        roots = stash_roots(['/plex/a', '/plex/a/b', '/other', '/plex/ab'], mappings)
        assert roots == ['/other', '/stash/a', '/stash/ab']

    def test_no_locations_means_everything(self):
        assert stash_roots([], []) is None

    def test_unquotable_root_means_everything(self):
        assert stash_roots(['/media/"odd"'], []) is None


class TestIndexStashPaths:
    def test_keyset_pages_and_exact_match(self):
        scenes = {i: [f'/data/s{i}.mp4'] for i in range(1, 8)}
        scenes[8] = ['/data/other/s8.mp4', '/data/s9.mp4']  # only first file counts
        stash = FakeStash(scenes)
        wanted = {'/data/s2.mp4': [], '/data/s7.mp4': [], '/data/s9.mp4': [], '/data/gone.mp4': []}

        found = index_stash_paths(stash, wanted, ['/data'], page_size=3)

        assert found == {'/data/s2.mp4': '2', '/data/s7.mp4': '7'}
        calls = stash.index_calls()
        assert [c['f']['id']['value'] for c in calls] == [0, 3, 6]
        assert all(c['f']['path'] == {'value': '"/data"', 'modifier': 'INCLUDES'} for c in calls)
        assert all(c['p']['per_page'] == 3 for c in calls)

    def test_no_roots_searches_everything(self):
        stash = FakeStash({1: ['/x/a.mp4']})
        assert index_stash_paths(stash, {'/x/a.mp4': []}, None) == {'/x/a.mp4': '1'}
        assert 'path' not in stash.index_calls()[0]['f']

    def test_each_root_searched(self):
        stash = FakeStash({1: ['/a/1.mp4'], 2: ['/b/2.mp4']})
        found = index_stash_paths(stash, {'/a/1.mp4': [], '/b/2.mp4': []}, ['/a', '/b'])
        assert found == {'/a/1.mp4': '1', '/b/2.mp4': '2'}

    def test_windows_paths_compare_case_insensitively(self):
        stash = FakeStash({1: [r'D:\Media\Clip.mp4']})
        found = index_stash_paths(stash, {'d:/media/clip.mp4': []}, None)
        assert found == {'d:/media/clip.mp4': '1'}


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
        assert result.plex_files['/stash/b.mp4'][0].key == '/library/metadata/11'
        assert ls.call_args.kwargs['names'] == ['Scenes']
        assert it.call_args.kwargs['unmatched_only'] is True
        # Searched only under the library's folder, mapped to Stash's view.
        assert {c['f']['path']['value'] for c in stash.index_calls()} == {'"/stash"'}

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
        assert [e.library for e in result.plex_files['/x/a.mp4']] == ['A', 'B']
        assert len(stash.index_calls()) == 1  # duplicate folder searched once


def test_collect_libraries_override_the_setting():
    stash = FakeStash({})
    with patch('plex.inventory.list_sections', return_value=[]) as ls:
        collect(_config(plex_libraries=['A', 'B']), stash, 'id', libraries=['C'])
    assert ls.call_args.kwargs['names'] == ['C']
