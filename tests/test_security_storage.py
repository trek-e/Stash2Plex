"""Regression tests for storage hardening (F-01 pickle removal, F-02 perms, atomic writes)."""

import json
import os
import pickle
import sqlite3
import stat
import sys
import tempfile
from unittest.mock import patch

import pytest

from sync_queue.dlq import DeadLetterQueue


def _mark_executed():
    os.environ["PLEXSYNC_PICKLE_EXECUTED"] = "1"


class _Boom:
    """Pickle payload that records execution if (wrongly) unpickled."""

    def __reduce__(self):
        return (_mark_executed, ())


@pytest.fixture(autouse=True)
def _clear_marker():
    os.environ.pop("PLEXSYNC_PICKLE_EXECUTED", None)
    yield
    os.environ.pop("PLEXSYNC_PICKLE_EXECUTED", None)


def test_dlq_stores_json_bytes_and_roundtrips(tmp_path):
    dlq = DeadLetterQueue(str(tmp_path))
    job = {"job_id": 1, "scene_id": 7, "data": {"title": "T"}}
    dlq.add(job, Exception("x"), 3)
    conn = sqlite3.connect(str(tmp_path / "dlq.db"))
    raw = conn.execute("SELECT job_data FROM dead_letters").fetchone()[0]
    conn.close()
    assert json.loads(raw.decode("utf-8")) == job
    assert dlq.get_by_id(1) == job


def test_dlq_rejects_legacy_pickle_without_executing(tmp_path):
    dlq = DeadLetterQueue(str(tmp_path))
    dlq.add({"job_id": 1, "scene_id": 7}, Exception("x"), 3)
    conn = sqlite3.connect(str(tmp_path / "dlq.db"))
    conn.execute("UPDATE dead_letters SET job_data = ?", (pickle.dumps(_Boom()),))
    conn.commit()
    conn.close()
    assert dlq.get_by_id(1) is None
    assert "PLEXSYNC_PICKLE_EXECUTED" not in os.environ


def test_queue_manager_prunes_legacy_pickle_rows_and_sets_perms(tmp_path):
    from sync_queue.manager import QueueManager

    data_dir = tmp_path / "data"
    qdir = data_dir / "queue"
    qdir.mkdir(parents=True)
    conn = sqlite3.connect(str(qdir / "data.db"))
    conn.execute(
        "CREATE TABLE ack_queue_default "
        "(_id INTEGER PRIMARY KEY AUTOINCREMENT, data BLOB, timestamp FLOAT, status INTEGER)"
    )
    conn.execute("INSERT INTO ack_queue_default (data, timestamp, status) VALUES (?, 1.0, 0)",
                 (pickle.dumps(_Boom()),))
    conn.execute("INSERT INTO ack_queue_default (data, timestamp, status) VALUES (?, 2.0, 0)",
                 (json.dumps({"scene_id": 5}).encode(),))
    conn.commit()
    conn.close()

    os.chmod(data_dir, 0o755)
    mgr = QueueManager(str(data_dir))
    assert "PLEXSYNC_PICKLE_EXECUTED" not in os.environ
    item = mgr._queue.get(block=False)
    assert item == {"scene_id": 5}
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(data_dir).st_mode) == 0o700


def test_operations_rejects_unsafe_table_name():
    from sync_queue.operations import _safe_table_name

    assert _safe_table_name("ack_queue_default") == "ack_queue_default"
    for bad in ("ack_queue_x; DROP TABLE y", "ack_queue", "other_table", "ack_queue_a-b"):
        with pytest.raises(ValueError):
            _safe_table_name(bad)


def test_operations_skips_legacy_pickle_blob(tmp_path):
    from sync_queue.operations import get_queued_scene_ids

    qdir = tmp_path / "queue"
    qdir.mkdir()
    conn = sqlite3.connect(str(qdir / "data.db"))
    conn.execute(
        "CREATE TABLE ack_queue_default "
        "(_id INTEGER PRIMARY KEY AUTOINCREMENT, data BLOB, timestamp FLOAT, status INTEGER)"
    )
    conn.execute("INSERT INTO ack_queue_default (data, timestamp, status) VALUES (?, 1.0, 0)",
                 (pickle.dumps(_Boom()),))
    conn.commit()
    conn.close()
    assert get_queued_scene_ids(str(qdir), completed_window=0) == set()
    assert "PLEXSYNC_PICKLE_EXECUTED" not in os.environ


def test_plex_cache_uses_json_and_purges_legacy(tmp_path):
    from diskcache import Cache
    from plex.cache import PlexCache, MatchCache

    legacy = Cache(str(tmp_path / "cache"))
    legacy.set("k", {"a": 1})
    legacy.set("boom", _Boom())
    legacy.close()

    pc = PlexCache(str(tmp_path))
    assert pc._cache.get("boom") is None
    pc._cache.set("k2", [{"key": "1", "title": "T"}])
    assert pc._cache.get("k2") == [{"key": "1", "title": "T"}]
    pc.close()
    assert "PLEXSYNC_PICKLE_EXECUTED" not in os.environ

    mc = MatchCache(str(tmp_path))
    mc.set_match("Movies", "/a.mkv", "/library/metadata/1")
    assert mc.get_match("Movies", "/a.mkv") == "/library/metadata/1"
    mc.close()


def test_device_identity_atomic_mkstemp_0600(tmp_path):
    from plex.device_identity import load_or_create_device_id

    with patch("plex.device_identity.tempfile.mkstemp", wraps=tempfile.mkstemp) as m:
        dev = load_or_create_device_id(str(tmp_path))
    assert m.called and m.call_args.kwargs["dir"] == str(tmp_path)
    assert json.load(open(tmp_path / "device_id.json"))["device_id"] == dev
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(tmp_path / "device_id.json").st_mode) == 0o600
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


def test_worker_state_writes_use_mkstemp(tmp_path):
    from worker.scan_throttle import _atomic_write_json

    target = tmp_path / "state.json"
    with patch("worker.scan_throttle.tempfile.mkstemp", wraps=tempfile.mkstemp) as m:
        _atomic_write_json(str(target), {"a": 1})
    assert m.called
    assert json.loads(target.read_text()) == {"a": 1}
    assert not (tmp_path / "state.json.tmp").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_orphan_cache_dir_symlink_not_followed(tmp_path):
    from sync_queue.maintenance import MaintenanceResult, _remove_orphan_cache_dirs

    data_dir = tmp_path / "data"
    outside = tmp_path / "outside"
    (outside / "cache").mkdir(parents=True)
    (outside / "cache" / "keep.txt").write_text("x")
    data_dir.mkdir()
    os.symlink(outside, data_dir / "cache")

    result = MaintenanceResult()
    _remove_orphan_cache_dirs(str(data_dir), result)
    assert (outside / "cache" / "keep.txt").exists()
    assert result.orphan_dirs_removed == 0


def test_orphan_cache_dir_inside_data_dir_removed(tmp_path):
    from sync_queue.maintenance import MaintenanceResult, _remove_orphan_cache_dirs

    (tmp_path / "cache" / "cache").mkdir(parents=True)
    result = MaintenanceResult()
    _remove_orphan_cache_dirs(str(tmp_path), result)
    assert result.orphan_dirs_removed == 1
    assert not (tmp_path / "cache" / "cache").exists()
