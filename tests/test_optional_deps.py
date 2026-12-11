"""Tests for the optional (Pillow) package install in Stash2Plex.py."""

import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import Stash2Plex
from Stash2Plex import _install_optional_deps, _needs_optional_deps, _OPTIONAL_MARKER

PILLOW = [("PIL", "Pillow>=10.1.0")]


def settings(**overrides):
    values = dict(sync_master=True, sync_poster=True, poster_style='fit',
                  sync_collection=True, collection_details=True)
    values.update(overrides)
    return SimpleNamespace(**values)


class TestNeedsOptionalDeps:

    def test_defaults_need_pillow(self):
        assert _needs_optional_deps(settings()) is True

    def test_crop_posters_and_no_collection_details(self):
        assert _needs_optional_deps(settings(poster_style='crop', collection_details=False)) is False

    def test_fit_posters_alone(self):
        assert _needs_optional_deps(settings(collection_details=False)) is True
        assert _needs_optional_deps(settings(collection_details=False, sync_poster=False)) is False

    def test_collection_details_alone(self):
        assert _needs_optional_deps(settings(poster_style='crop')) is True
        assert _needs_optional_deps(settings(poster_style='crop', sync_collection=False)) is False

    def test_nothing_without_sync_master(self):
        assert _needs_optional_deps(settings(sync_master=False)) is False


@pytest.fixture
def no_install():
    """Patch out every way of installing, and report what was tried."""
    pip = MagicMock()
    with patch('subprocess.run', pip), \
            patch.dict('sys.modules', {'PythonDepManager': MagicMock()}):
        yield pip


class TestInstallOptionalDeps:

    def test_nothing_to_do_when_installed(self, tmp_path, no_install):
        with patch.object(Stash2Plex, '_check_missing', return_value=[]):
            _install_optional_deps(str(tmp_path))
        no_install.assert_not_called()
        assert not (tmp_path / _OPTIONAL_MARKER).exists()

    def test_failed_install_leaves_a_marker_and_waits_a_day(self, tmp_path, no_install):
        with patch.object(Stash2Plex, '_check_missing', return_value=PILLOW), \
                patch.object(Stash2Plex, 'log_warn') as warn:
            _install_optional_deps(str(tmp_path))
            assert no_install.call_count == 1
            assert (tmp_path / _OPTIONAL_MARKER).exists()
            assert 'Trying again in a day' in warn.call_args.args[0]

            _install_optional_deps(str(tmp_path))
            assert no_install.call_count == 1

    def test_marker_is_written_before_the_attempt(self, tmp_path, no_install):
        marker = tmp_path / _OPTIONAL_MARKER
        seen = []
        no_install.side_effect = lambda *a, **k: seen.append(marker.exists())
        with patch.object(Stash2Plex, '_check_missing', return_value=PILLOW), \
                patch.object(Stash2Plex, 'log_warn'):
            _install_optional_deps(str(tmp_path))
        assert seen == [True]

    def test_retries_after_a_day(self, tmp_path, no_install):
        marker = tmp_path / _OPTIONAL_MARKER
        marker.write_text('Pillow')
        old = time.time() - Stash2Plex._OPTIONAL_RETRY_SECONDS - 60
        os.utime(marker, (old, old))
        with patch.object(Stash2Plex, '_check_missing', return_value=PILLOW), \
                patch.object(Stash2Plex, 'log_warn'):
            _install_optional_deps(str(tmp_path))
        assert no_install.call_count == 1

    def test_marker_dated_in_the_future_counts_as_expired(self, tmp_path, no_install):
        marker = tmp_path / _OPTIONAL_MARKER
        marker.write_text('Pillow')
        future = time.time() + 7 * 24 * 3600
        os.utime(marker, (future, future))
        with patch.object(Stash2Plex, '_check_missing', return_value=PILLOW), \
                patch.object(Stash2Plex, 'log_warn'):
            _install_optional_deps(str(tmp_path))
        assert no_install.call_count == 1

    def test_success_removes_the_marker_and_loads_pillow(self, tmp_path, no_install):
        # Missing at first, installed by PythonDepManager.
        checks = iter([PILLOW, []])
        with patch.object(Stash2Plex, '_check_missing', side_effect=lambda deps: next(checks)), \
                patch('plex.collection_art.refresh') as refresh:
            _install_optional_deps(str(tmp_path))
        no_install.assert_not_called()
        refresh.assert_called_once()
        assert not (tmp_path / _OPTIONAL_MARKER).exists()

    def test_pip_is_the_fallback(self, tmp_path, no_install):
        checks = iter([PILLOW, PILLOW, []])
        with patch.object(Stash2Plex, '_check_missing', side_effect=lambda deps: next(checks)), \
                patch('plex.collection_art.refresh'):
            _install_optional_deps(str(tmp_path))
        assert 'Pillow>=10.1.0' in no_install.call_args.args[0]
        assert not (tmp_path / _OPTIONAL_MARKER).exists()


class TestInitializeInstallsOnlyForTasks:

    @pytest.fixture
    def init_env(self, tmp_path):
        with patch.object(Stash2Plex, 'get_plugin_data_dir', return_value=str(tmp_path)), \
                patch.object(Stash2Plex, 'configure_plex_device_identity', return_value='x' * 16), \
                patch.object(Stash2Plex, 'load_sync_timestamps', return_value={}), \
                patch.object(Stash2Plex, 'QueueManager'), \
                patch.object(Stash2Plex, 'DeadLetterQueue'), \
                patch.object(Stash2Plex, 'SyncWorker') as worker_cls, \
                patch.object(Stash2Plex, '_install_optional_deps') as install:
            worker_cls.return_value.try_start_exclusive.return_value = True
            yield install

    CONFIG = {'plex_url': 'http://plex:32400', 'plex_token': 'a' * 20}

    def test_task_run_installs(self, init_env, tmp_path):
        assert Stash2Plex.initialize(dict(self.CONFIG), start_worker=True)
        init_env.assert_called_once_with(str(tmp_path))

    def test_hook_run_does_not(self, init_env):
        assert Stash2Plex.initialize(dict(self.CONFIG), start_worker=False)
        init_env.assert_not_called()

    def test_not_needed_by_the_settings(self, init_env):
        config = dict(self.CONFIG, poster_style='crop', collection_details=False)
        assert Stash2Plex.initialize(config, start_worker=True)
        init_env.assert_not_called()

    def test_install_error_does_not_stop_the_plugin(self, init_env):
        init_env.side_effect = RuntimeError('boom')
        assert Stash2Plex.initialize(dict(self.CONFIG), start_worker=True)
