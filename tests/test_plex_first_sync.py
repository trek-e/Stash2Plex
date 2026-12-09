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
