"""
Tests for the sync_scenes task mode, which backs the "Sync to Plex" buttons
in the Stash UI (ui/stash2plex-scene-sync.js).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import Stash2Plex
from Stash2Plex import (
    _parse_scene_ids,
    _fetch_scenes_by_ids,
    handle_scene_sync,
    handle_task,
)


def _scene(scene_id, path=True):
    return {
        'id': str(scene_id),
        'title': f'Scene {scene_id}',
        'details': None,
        'date': None,
        'rating100': None,
        'updated_at': '2026-01-01T00:00:00Z',
        'files': [{'path': f'/media/{scene_id}.mp4'}] if path else [],
        'studio': None,
        'performers': [],
        'tags': [],
        'paths': {'screenshot': None, 'preview': None},
    }


class FakeStash:
    """Answers findScenes(ids:) and findScene(id:) like Stash v0.32 does,
    recording every call: findScenes fails outright if any ID is missing,
    findScene returns null for a missing ID."""

    def __init__(self, scenes):
        self.scenes = {str(s['id']): s for s in scenes}
        self.calls = []

    def call_GQL(self, query, variables=None):
        self.calls.append((query, variables))
        if 'ids' in variables:
            missing = [i for i in variables['ids'] if i not in self.scenes]
            if missing:
                raise RuntimeError(f"scene with id {missing[0]} not found")
            return {'findScenes': {'scenes': [self.scenes[i] for i in variables['ids']]}}
        return {'findScene': self.scenes.get(variables['id'])}

    def batch_calls(self):
        return [v for _, v in self.calls if 'ids' in v]


def _queue(enqueued=True):
    q = MagicMock()
    q.try_enqueue.return_value = SimpleNamespace(enqueued=enqueued)
    return q


def _logged(mock_log):
    return " | ".join(c.args[0] for c in mock_log.call_args_list)


class TestParseSceneIds:
    def test_list_of_strings_and_ints(self):
        assert _parse_scene_ids(['3', 1, ' 2 ']) == [3, 1, 2]

    def test_comma_string(self):
        assert _parse_scene_ids('5, 6,7') == [5, 6, 7]

    def test_single_value(self):
        assert _parse_scene_ids(42) == [42]
        assert _parse_scene_ids('42') == [42]

    def test_drops_bad_values_and_duplicates(self):
        assert _parse_scene_ids(['1', 'x', '', '-4', '0', 1.5, True, None, '1', 2]) == [1, 2]

    def test_empty(self):
        assert _parse_scene_ids(None) == []
        assert _parse_scene_ids([]) == []
        assert _parse_scene_ids('') == []


class TestFetchScenesByIds:
    def test_chunks_and_bounds_page_size(self):
        stash = FakeStash([_scene(i) for i in range(1, 251)])
        scenes = _fetch_scenes_by_ids(list(range(1, 251)), stash)

        assert len(scenes) == 250
        assert [len(v['ids']) for v in stash.batch_calls()] == [100, 100, 50]
        for variables in stash.batch_calls():
            # Every query is bounded: never per_page -1, always one page.
            assert variables['filter'] == {'per_page': len(variables['ids']), 'page': 1}
            assert all(isinstance(i, str) for i in variables['ids'])

    def test_missing_id_falls_back_to_one_by_one_for_that_chunk_only(self):
        ids = list(range(1, 151))
        stash = FakeStash([_scene(i) for i in ids if i != 120])
        scenes = _fetch_scenes_by_ids(ids, stash)

        assert sorted(int(s['id']) for s in scenes) == [i for i in ids if i != 120]
        # Chunk 1 (1-100) in one query; chunk 2 failed, then 50 single fetches.
        assert len(stash.batch_calls()) == 2
        singles = [v['id'] for _, v in stash.calls if 'id' in v]
        assert singles == [str(i) for i in range(101, 151)]

    def test_single_fetch_error_propagates(self):
        stash = MagicMock()
        stash.call_GQL.side_effect = RuntimeError('Stash is down')
        with pytest.raises(RuntimeError):
            _fetch_scenes_by_ids([1], stash)

    def test_query_uses_ids_and_batch_fragment(self):
        stash = FakeStash([_scene(1), _scene(2)])
        _fetch_scenes_by_ids([1, 2], stash)
        query = stash.calls[0][0]
        assert 'findScenes(ids: $ids' in query
        assert 'files { path }' in query

    def test_single_id_uses_find_scene(self):
        stash = FakeStash([_scene(5)])
        scenes = _fetch_scenes_by_ids([5], stash)
        assert [s['id'] for s in scenes] == ['5']
        assert stash.batch_calls() == []
        assert 'findScene(id: $id)' in stash.calls[0][0]
        assert 'files { path }' in stash.calls[0][0]


class TestHandleSceneSync:
    def test_queues_scenes_even_if_already_synced(self):
        stash = FakeStash([_scene(1), _scene(2)])
        queue = _queue()
        with patch.object(Stash2Plex, 'queue_manager', queue), \
             patch.object(Stash2Plex, '_is_already_synced', return_value=True) as synced, \
             patch.object(Stash2Plex, 'log_info') as log_info:
            handle_scene_sync(['1', '2'], stash)

        synced.assert_not_called()
        assert [c.args[0] for c in queue.try_enqueue.call_args_list] == [1, 2]
        for c in queue.try_enqueue.call_args_list:
            assert c.args[1] == 'metadata'
            assert c.args[2]['path'] == f'/media/{c.args[0]}.mp4'
        assert 'queued 2 scenes' in _logged(log_info)

    def test_reports_missing_no_file_and_already_queued(self):
        stash = FakeStash([_scene(1), _scene(2, path=False)])
        queue = _queue(enqueued=False)
        with patch.object(Stash2Plex, 'queue_manager', queue), \
             patch.object(Stash2Plex, 'log_info') as log_info:
            handle_scene_sync([1, 2, 99], stash)

        assert queue.try_enqueue.call_count == 1
        msg = _logged(log_info)
        assert 'queued 0 scenes' in msg
        assert '1 already in queue' in msg
        assert '1 without files' in msg
        assert '1 not found in Stash (99)' in msg

    def test_single_scene_wording(self):
        stash = FakeStash([_scene(7)])
        with patch.object(Stash2Plex, 'queue_manager', _queue()), \
             patch.object(Stash2Plex, 'log_info') as log_info:
            handle_scene_sync([7], stash)
        assert _logged(log_info) == 'Sync to Plex: queued 1 scene'

    def test_caps_request_size(self):
        ids = list(range(1, Stash2Plex._MAX_SYNC_SCENE_IDS + 11))
        stash = FakeStash([])
        with patch.object(Stash2Plex, 'queue_manager', _queue()), \
             patch.object(Stash2Plex, 'log_warn') as log_warn, \
             patch.object(Stash2Plex, 'log_info'):
            handle_scene_sync(ids, stash)

        asked = len([v for _, v in stash.calls if 'id' in v])
        assert asked == Stash2Plex._MAX_SYNC_SCENE_IDS
        assert 'syncing the first' in _logged(log_warn)

    def test_no_ids(self):
        stash = FakeStash([])
        with patch.object(Stash2Plex, 'queue_manager', _queue()), \
             patch.object(Stash2Plex, 'log_warn') as log_warn:
            handle_scene_sync(['nope'], stash)
        assert stash.calls == []
        assert 'no valid scene IDs' in _logged(log_warn)

    def test_no_stash(self):
        with patch.object(Stash2Plex, 'log_error') as log_error:
            handle_scene_sync([1], None)
        assert 'No Stash connection' in _logged(log_error)

    def test_fetch_error_is_logged_not_raised(self):
        stash = MagicMock()
        stash.call_GQL.side_effect = RuntimeError('boom')
        queue = _queue()
        with patch.object(Stash2Plex, 'queue_manager', queue), \
             patch.object(Stash2Plex, 'log_error') as log_error:
            handle_scene_sync([1], stash)
        queue.try_enqueue.assert_not_called()
        assert 'could not fetch scenes' in _logged(log_error)


class TestDispatch:
    def test_handle_task_routes_sync_scenes(self):
        stash = object()
        with patch.object(Stash2Plex, 'handle_scene_sync') as scene_sync, \
             patch.object(Stash2Plex, 'handle_bulk_sync') as bulk:
            handle_task({'mode': 'sync_scenes', 'scene_ids': ['4']}, stash=stash)
        scene_sync.assert_called_once_with(['4'], stash)
        bulk.assert_not_called()

    def test_sync_scenes_is_not_a_management_mode(self):
        # It enqueues work, so main() must wait for the worker to drain it.
        import inspect
        src = inspect.getsource(Stash2Plex.main)
        line = next(l for l in src.splitlines() if 'management_modes = {' in l)
        assert "'sync_scenes'" not in line


class TestSyncAgainAfterARecentSync:
    """The button must queue a scene even when it was synced in the last
    week; try_enqueue skips those by default."""

    def test_scene_completed_recently_is_queued_again(self, real_queue_manager):
        stash = FakeStash([_scene(1)])
        with patch.object(Stash2Plex, 'queue_manager', real_queue_manager), \
             patch.object(Stash2Plex, 'log_info') as log_info:
            handle_scene_sync([1], stash)
            job = real_queue_manager.get_pending(timeout=1)
            assert job and job['scene_id'] == 1
            real_queue_manager.ack(job)          # synced
            handle_scene_sync([1], stash)        # clicked again

        assert 'queued 1 scene' in [c.args[0] for c in log_info.call_args_list][-1]
        again = real_queue_manager.get_pending(timeout=1)
        assert again and again['scene_id'] == 1

    def test_scene_still_pending_is_not_queued_twice(self, real_queue_manager):
        stash = FakeStash([_scene(1)])
        with patch.object(Stash2Plex, 'queue_manager', real_queue_manager), \
             patch.object(Stash2Plex, 'log_info') as log_info:
            handle_scene_sync([1], stash)
            handle_scene_sync([1], stash)
        assert '1 already in queue' in log_info.call_args_list[-1].args[0]


class TestProcessCapWarning:
    """When the process cap is reached, a task the user started says so;
    hooks stay quiet as before."""

    def _run_main(self, tmp_path, payload, capsys):
        import io, json
        guard = MagicMock()
        guard.acquire.return_value = False
        guard.max_processes = 5
        with patch('sys.stdin', io.StringIO(json.dumps(payload))), \
             patch('sync_queue.process_guard.ProcessGuard', return_value=guard), \
             patch.object(Stash2Plex, 'get_plugin_data_dir', return_value=str(tmp_path)), \
             patch.object(Stash2Plex, 'get_stash_interface', return_value=MagicMock()), \
             patch.object(Stash2Plex, 'log_warn') as log_warn, \
             patch.object(Stash2Plex, 'log_trace') as log_trace:
            Stash2Plex.main()
        out = capsys.readouterr().out
        return log_warn, log_trace, out

    def test_task_warns(self, tmp_path, capsys):
        log_warn, _, out = self._run_main(
            tmp_path, {'args': {'mode': 'sync_scenes', 'scene_ids': ['1']}, 'server_connection': {}}, capsys)
        assert "Task 'sync_scenes' not run" in log_warn.call_args.args[0]
        assert '"output": "ok"' in out

    def test_hook_stays_at_trace(self, tmp_path, capsys):
        payload = {'args': {'hookContext': {'type': 'Scene.Update.Post', 'id': 1,
                                            'input': {'stash_ids': []}}},
                   'server_connection': {}}
        log_warn, log_trace, _ = self._run_main(tmp_path, payload, capsys)
        log_warn.assert_not_called()
        assert any('concurrency cap' in c.args[0] for c in log_trace.call_args_list)
