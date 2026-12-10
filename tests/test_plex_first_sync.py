"""Sync All Scenes starts from the files in Plex (Stash2Plex._fetch_scenes_for_sync)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import Stash2Plex
from plex.inventory import PlexFile
from reconciliation.plex_first import PlexFirstResult


def _result():
    scene = {'id': '1', 'files': [{'path': '/stash/A.mp4'}]}
    no_file = {'id': '2', 'files': []}
    return PlexFirstResult(
        scenes=[scene, no_file],
        plex_files={'/stash/A.mp4': [
            PlexFile('Scenes', '/library/metadata/10', '/plex/A.mp4', {}),
            PlexFile('Other', '/library/metadata/20', '/plex/A.mp4', {}),
        ]},
        plex_file_count=2, not_in_stash=0, libraries=['Scenes', 'Other'],
    )


def test_all_starts_from_plex_and_primes_match_cache(tmp_path):
    stash = MagicMock()
    cache = MagicMock()
    with patch.object(Stash2Plex, 'config', SimpleNamespace()), \
         patch('reconciliation.plex_first.collect', return_value=_result()) as collect, \
         patch('plex.cache.MatchCache', return_value=cache), \
         patch.object(Stash2Plex, 'get_plugin_data_dir', return_value=str(tmp_path)):
        scenes = Stash2Plex._fetch_scenes_for_sync('all', stash)

    assert [s['id'] for s in scenes] == ['1', '2']
    stash.find_scenes.assert_not_called()
    assert collect.call_args.args[2] == Stash2Plex._BATCH_FRAGMENT
    # Keyed by the Stash path, as the worker looks it up, once per library.
    assert [c.args for c in cache.set_match.call_args_list] == [
        ('Scenes', '/stash/A.mp4', '/library/metadata/10'),
        ('Other', '/stash/A.mp4', '/library/metadata/20'),
    ]
    cache.close.assert_called_once()


def test_all_logs_and_returns_nothing_when_plex_fails():
    with patch.object(Stash2Plex, 'config', SimpleNamespace()), \
         patch('reconciliation.plex_first.collect', side_effect=RuntimeError('401')), \
         patch.object(Stash2Plex, 'log_error') as log_error:
        assert Stash2Plex._fetch_scenes_for_sync('all', MagicMock()) == []
    assert '401' in log_error.call_args.args[0]


def test_all_without_config():
    with patch.object(Stash2Plex, 'config', None), \
         patch('reconciliation.plex_first.collect') as collect:
        assert Stash2Plex._fetch_scenes_for_sync('all', MagicMock()) == []
    collect.assert_not_called()


def test_cache_failure_does_not_stop_the_sync():
    with patch.object(Stash2Plex, 'config', SimpleNamespace()), \
         patch('reconciliation.plex_first.collect', return_value=_result()), \
         patch('plex.cache.MatchCache', side_effect=OSError('read-only')):
        scenes = Stash2Plex._fetch_scenes_for_sync('all', MagicMock())
    assert len(scenes) == 2


def test_recent_still_starts_from_stash():
    stash = MagicMock()
    stash.find_scenes.return_value = [{'id': '5'}]
    with patch('reconciliation.plex_first.collect') as collect:
        scenes = Stash2Plex._fetch_scenes_for_sync('recent', stash)
    assert scenes == [{'id': '5'}]
    collect.assert_not_called()
    assert 'updated_at' in stash.find_scenes.call_args.kwargs['f']


# --- sync_library: Sync All for named libraries (settings window "Sync now") ---

def _cfg(libraries):
    return SimpleNamespace(plex_libraries=libraries)


def test_parse_library_names():
    assert Stash2Plex._parse_library_names(None) == []
    assert Stash2Plex._parse_library_names('A, B ,A') == ['A', 'B']
    assert Stash2Plex._parse_library_names(['Movies (Archive)', ' ']) == ['Movies (Archive)']


def test_handle_task_routes_sync_library():
    with patch.object(Stash2Plex, 'handle_library_sync') as lib, \
         patch.object(Stash2Plex, 'handle_bulk_sync') as bulk:
        Stash2Plex.handle_task({'mode': 'sync_library', 'library': 'Gangbang'}, stash='S')
    lib.assert_called_once_with('Gangbang', 'S')
    bulk.assert_not_called()


def test_sync_library_uses_only_that_library():
    with patch.object(Stash2Plex, 'config', _cfg([])), \
         patch('reconciliation.plex_first.collect', return_value=_result()) as collect, \
         patch('plex.cache.MatchCache'), \
         patch.object(Stash2Plex, 'queue_manager', MagicMock()):
        Stash2Plex.handle_library_sync('Gangbang', MagicMock())
    assert collect.call_args.kwargs['libraries'] == ['Gangbang']


def test_sync_library_refuses_library_outside_plex_library():
    with patch.object(Stash2Plex, 'config', _cfg(['Scenes'])), \
         patch.object(Stash2Plex, 'handle_bulk_sync') as bulk, \
         patch.object(Stash2Plex, 'log_error') as log_error:
        Stash2Plex.handle_library_sync('Other', MagicMock())
    bulk.assert_not_called()
    assert 'plex_library' in log_error.call_args.args[0]


def test_sync_library_keeps_the_configured_ones():
    with patch.object(Stash2Plex, 'config', _cfg(['Scenes', 'More'])), \
         patch.object(Stash2Plex, 'handle_bulk_sync') as bulk, \
         patch.object(Stash2Plex, 'log_error'):
        Stash2Plex.handle_library_sync(['Other', 'More'], 'S')
    bulk.assert_called_once_with('all', 'S', libraries=['More'])


def test_sync_library_without_name():
    with patch.object(Stash2Plex, 'handle_bulk_sync') as bulk, \
         patch.object(Stash2Plex, 'log_warn') as warn:
        Stash2Plex.handle_library_sync('', MagicMock())
    bulk.assert_not_called()
    assert 'no library' in warn.call_args.args[0]


def test_sync_library_is_not_a_management_mode():
    import inspect
    line = next(l for l in inspect.getsource(Stash2Plex.main).splitlines() if 'management_modes = {' in l)
    assert "'sync_library'" not in line


def test_sync_library_matches_plex_library_ignoring_case():
    with patch.object(Stash2Plex, 'config', _cfg(['adult'])), \
         patch.object(Stash2Plex, 'handle_bulk_sync') as bulk:
        Stash2Plex.handle_library_sync('Adult', 'S')
    bulk.assert_called_once_with('all', 'S', libraries=['Adult'])


def test_sync_library_list_items_are_not_split_on_commas():
    with patch.object(Stash2Plex, 'config', _cfg([])), \
         patch.object(Stash2Plex, 'handle_bulk_sync') as bulk:
        Stash2Plex.handle_library_sync(['Movies, Adult'], 'S')
    bulk.assert_called_once_with('all', 'S', libraries=['Movies, Adult'])


def test_all_notes_which_listed_libraries_hold_each_file(tmp_path):
    result = _result()
    result.plex_files['/stash/A.mp4'].pop()  # only 'Scenes' holds it now
    with patch.object(Stash2Plex, 'config', SimpleNamespace()), \
         patch('reconciliation.plex_first.collect', return_value=result), \
         patch('plex.cache.MatchCache', return_value=MagicMock()), \
         patch.object(Stash2Plex, 'get_plugin_data_dir', return_value=str(tmp_path)):
        scenes = Stash2Plex._fetch_scenes_for_sync('all', MagicMock())

    assert scenes[0]['_plex_listing'] == {'libraries': ['Scenes', 'Other'], 'holding': ['Scenes']}
    assert '_plex_listing' not in scenes[1]  # no file, nothing to note


def test_bulk_sync_passes_the_listing_to_the_job(tmp_path):
    listing = {'libraries': ['Scenes', 'Other'], 'holding': ['Scenes']}
    scene = {'id': '7', 'title': 'T', 'files': [{'path': '/stash/A.mp4'}], '_plex_listing': listing}
    plain = {'id': '8', 'title': 'U', 'files': [{'path': '/stash/B.mp4'}]}
    qm = MagicMock()
    qm.try_enqueue.return_value = SimpleNamespace(enqueued=True)
    with patch.object(Stash2Plex, '_fetch_scenes_for_sync', return_value=[scene, plain]), \
         patch.object(Stash2Plex, 'queue_manager', qm), \
         patch.object(Stash2Plex, 'get_plugin_data_dir', return_value=str(tmp_path)), \
         patch.object(Stash2Plex, 'load_sync_timestamps', return_value={}):
        Stash2Plex.handle_bulk_sync('all', MagicMock())

    jobs = {c.args[0]: c.args[2] for c in qm.try_enqueue.call_args_list}
    assert jobs[7]['plex_listing'] == listing
    assert jobs[7]['path'] == '/stash/A.mp4'
    assert 'plex_listing' not in jobs[8]
    assert '_plex_listing' not in jobs[7]


class _Section:
    def __init__(self, title):
        self.title = title


def _titles(sections):
    return [s.title for s in sections]


def test_worker_skips_listed_libraries_without_the_file():
    from worker.processor import SyncWorker
    sections = [_Section('Scenes'), _Section('Other'), _Section('Extra')]
    data = {'plex_listing': {'libraries': ['scenes', 'Other'], 'holding': ['SCENES']}}
    # 'Other' was listed and doesn't hold it; 'Extra' wasn't listed, so it stays.
    assert _titles(SyncWorker._sections_to_search(sections, data)) == ['Scenes', 'Extra']


def test_worker_searches_everything_without_a_listing():
    from worker.processor import SyncWorker
    sections = [_Section('Scenes'), _Section('Other')]
    for data in ({}, {'plex_listing': None}, {'plex_listing': 'junk'},
                 {'plex_listing': {'libraries': [], 'holding': []}}, None):
        assert _titles(SyncWorker._sections_to_search(sections, data)) == ['Scenes', 'Other']


def test_worker_keeps_all_libraries_rather_than_none():
    from worker.processor import SyncWorker
    sections = [_Section('Scenes'), _Section('Other')]
    data = {'plex_listing': {'libraries': ['Scenes', 'Other'], 'holding': []}}
    assert _titles(SyncWorker._sections_to_search(sections, data)) == ['Scenes', 'Other']
