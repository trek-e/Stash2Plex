"""The job_delay_ms setting: the pause after each synced scene."""

from unittest.mock import MagicMock, patch

import pytest

from validation.config import Stash2PlexConfig


def _config(**kw):
    return Stash2PlexConfig(plex_url="http://localhost:32400", plex_token="abcdefghijklmnopqrst", **kw)


class TestSetting:
    def test_default_keeps_the_old_pause(self):
        assert _config().job_delay_ms == 150

    @pytest.mark.parametrize('value, expected', [
        (0, 0), (40, 40), ('25', 25), (' 25 ', 25), ('30ms', 30), (12.6, 13), ('', 150), (None, 150),
    ])
    def test_values(self, value, expected):
        with patch('validation.config.log_warn') as warn:
            assert _config(job_delay_ms=value).job_delay_ms == expected
        warn.assert_not_called()

    @pytest.mark.parametrize('value, expected', [
        (-5, 0), (99999, 5000), ('inf', 5000), ('1e999', 5000), ('-inf', 0),
        ('fast', 150), ('nan', 150), (True, 150), ([1], 150),
    ])
    def test_odd_values_warn_and_are_made_usable(self, value, expected):
        with patch('validation.config.log_warn') as warn:
            assert _config(job_delay_ms=value).job_delay_ms == expected
        warn.assert_called_once()

    def test_logged_with_the_config(self):
        with patch('validation.config.log_info') as info:
            _config(job_delay_ms=0).log_config()
        assert 'job_delay_ms=0' in info.call_args_list[0].args[0]


class TestWorker:
    @pytest.fixture
    def worker(self, mock_queue_manager, mock_dlq, tmp_path):
        from worker.processor import SyncWorker
        return SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq,
                          config=_config(job_delay_ms=0), data_dir=str(tmp_path))

    def test_seconds_from_the_setting(self, worker):
        assert worker.job_delay_secs() == 0.0
        worker.config = _config(job_delay_ms=250)
        assert worker.job_delay_secs() == 0.25

    def test_unusable_config_value_falls_back(self, worker):
        worker.config = MagicMock(job_delay_ms='x')
        assert worker.job_delay_secs() == 0.15

    def test_worker_loop_does_not_pause_when_zero(self, worker):
        worker.running = True
        item = {'scene_id': 1}
        calls = []

        def handle(*a):
            calls.append(1)
            worker.running = False
            return 'success'

        worker.queue_manager.get_pending.return_value = item
        with patch.object(worker, '_handle_job', side_effect=handle), \
                patch.object(worker, '_is_ready_for_retry', return_value=True), \
                patch('worker.processor.time.sleep') as sleep:
            worker._worker_loop()
        assert calls == [1]
        assert all(c.args[0] != 0.15 for c in sleep.call_args_list)
        assert sleep.call_count == 0

    def test_worker_loop_pauses_for_the_setting(self, worker):
        worker.config = _config(job_delay_ms=400)
        worker.running = True

        def handle(*a):
            worker.running = False
            return 'success'

        worker.queue_manager.get_pending.return_value = {'scene_id': 1}
        with patch.object(worker, '_handle_job', side_effect=handle), \
                patch.object(worker, '_is_ready_for_retry', return_value=True), \
                patch('worker.processor.time.sleep') as sleep:
            worker._worker_loop()
        sleep.assert_called_once_with(0.4)
