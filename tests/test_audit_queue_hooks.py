"""Regression tests for queue, DLQ, process guard, logging, and hook audit findings."""

import json
import os
import json
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def _jb(obj):
    """Serialize a job as JSON bytes (matches production storage format)."""
    return json.dumps(obj).encode('utf-8')


# ---------------------------------------------------------------------------
# H4: process_queue.py SyncWorker instantiation & ack/fail delegation
# ---------------------------------------------------------------------------

class TestProcessQueueH4:
    def test_process_queue_passes_queue_manager_and_acks_or_fails(self, tmp_path):
        import process_queue as pq_mod

        mock_qm = MagicMock()
        job1 = {"job_id": 1, "scene_id": 101, "data": {"title": "Good"}}
        job2 = {"job_id": 2, "scene_id": 102, "data": {"title": "Bad"}}
        mock_qm.get_pending.side_effect = [job1, job2, None]

        mock_dlq = MagicMock()
        mock_worker = MagicMock()
        mock_worker._process_job.side_effect = [None, RuntimeError("boom")]

        config = {
            "plex_url": "http://localhost:32400",
            "plex_token": "valid-plex-token-1234567890",
            "plex_library": "Movies",
        }

        with patch("plex.device_identity.configure_plex_device_identity", return_value="dev-12345678"), \
             patch("sync_queue.operations.get_stats", return_value={"pending": 2, "ready": 2}), \
             patch("sync_queue.manager.QueueManager", return_value=mock_qm), \
             patch("sync_queue.dlq.DeadLetterQueue", return_value=mock_dlq), \
             patch("worker.processor.SyncWorker", return_value=mock_worker) as worker_cls:
            rc = pq_mod.process_queue(str(tmp_path), config)

        assert rc == 1
        worker_cls.assert_called_once()
        call_kwargs = worker_cls.call_args.kwargs
        assert call_kwargs["queue_manager"] is mock_qm
        assert "queue" not in call_kwargs

        mock_qm.ack.assert_called_once_with(job1)
        mock_qm.fail.assert_called_once_with(job2)
        mock_dlq.add.assert_called_once()
        assert not hasattr(mock_worker, "_handle_failure") or mock_worker._handle_failure.call_count == 0


# ---------------------------------------------------------------------------
# H5: drain_trigger.py locks cooldown + live_count + atomic marker before Popen
# ---------------------------------------------------------------------------

class TestDrainTriggerH5:
    def test_marker_written_before_popen_under_lock(self, tmp_path):
        from sync_queue.drain_trigger import QueueDrainTrigger

        marker = tmp_path / "hook_autodrain.last"
        lock_file = tmp_path / "hook_autodrain.lock"
        seen_marker_before_popen = {}

        class FakeStdin:
            def write(self, _): pass
            def close(self): pass

        def fake_popen(*args, **kwargs):
            seen_marker_before_popen["exists"] = marker.exists()
            seen_marker_before_popen["lock_exists"] = lock_file.exists()
            return SimpleNamespace(pid=9999, stdin=FakeStdin(), kill=lambda: None)

        with patch("sync_queue.drain_trigger.subprocess.Popen", side_effect=fake_popen):
            res = QueueDrainTrigger(
                plugin_dir="/plugin",
                data_dir=str(tmp_path),
                python_executable="/python",
                cooldown_secs=8,
                enabled=True,
            ).trigger()

        assert res.triggered is True
        assert seen_marker_before_popen["exists"] is True
        assert seen_marker_before_popen["lock_exists"] is True

    def test_concurrent_triggers_only_spawn_once(self, tmp_path):
        from sync_queue.drain_trigger import QueueDrainTrigger

        spawn_count = 0
        count_lock = threading.Lock()

        class FakeStdin:
            def write(self, _): pass
            def close(self): pass

        def fake_popen(*args, **kwargs):
            nonlocal spawn_count
            with count_lock:
                spawn_count += 1
            return SimpleNamespace(pid=1000 + spawn_count, stdin=FakeStdin(), kill=lambda: None)

        results = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            r = QueueDrainTrigger(
                plugin_dir="/plugin",
                data_dir=str(tmp_path),
                python_executable="/python",
                cooldown_secs=30,
                enabled=True,
            ).trigger()
            results.append(r)

        with patch("sync_queue.drain_trigger.subprocess.Popen", side_effect=fake_popen):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert spawn_count == 1
        assert sum(1 for r in results if r.triggered) == 1
        assert sum(1 for r in results if not r.triggered and r.reason == "cooldown") == 3


# ---------------------------------------------------------------------------
# H6: ProcessGuard does not truncate locked slot PID and opens a+ in live_count
# ---------------------------------------------------------------------------

class TestProcessGuardH6:
    def test_acquire_preserves_locked_slot_pid(self, tmp_path):
        from sync_queue.process_guard import ProcessGuard
        from shared.file_lock import lock_exclusive, unlock

        guard = ProcessGuard(str(tmp_path), max_processes=1)
        guard._ensure_dir()
        slot_path = guard._slot_path(0)

        # Simulate another process holding slot 0 with its PID written
        with open(slot_path, "w") as holder_fd:
            assert lock_exclusive(holder_fd, blocking=False) is True
            holder_fd.write("54321")
            holder_fd.flush()

            try:
                # Second ProcessGuard tries to acquire; must fail and NOT truncate PID
                guard2 = ProcessGuard(str(tmp_path), max_processes=1)
                with patch("sync_queue.process_guard.lock_exclusive", return_value=False):
                    assert guard2.acquire() is False

                with open(slot_path, "r") as check_fd:
                    assert check_fd.read() == "54321"
            finally:
                unlock(holder_fd)

    def test_live_count_does_not_create_missing_slots_and_opens_writable(self, tmp_path):
        from sync_queue.process_guard import ProcessGuard

        guard = ProcessGuard(str(tmp_path), max_processes=3)
        assert guard.live_count() == 0
        # Should not create slot files when none exist
        for n in range(3):
            assert not os.path.exists(guard._slot_path(n))

        # When a slot file exists, live_count opens it in writable mode ('a+')
        guard._ensure_dir()
        slot0 = guard._slot_path(0)
        with open(slot0, "w") as f:
            f.write("123")

        observed_modes = []
        real_open = open

        def spy_open(file, mode="r", *args, **kwargs):
            if str(file) == slot0:
                observed_modes.append(mode)
            return real_open(file, mode, *args, **kwargs)

        with patch("builtins.open", side_effect=spy_open):
            assert guard.live_count() == 0

        assert observed_modes == ["a+"]


# ---------------------------------------------------------------------------
# H7: Single SQLite pass in try_enqueue, composite index, and acked pruning
# ---------------------------------------------------------------------------

class TestQueueDedupSinglePassH7:
    def test_try_enqueue_uses_single_sqlite_pass_and_creates_index_and_prunes(self, tmp_path):
        from sync_queue.manager import QueueManager
        from sync_queue.operations import _last_prune_times, get_queued_scene_ids

        queue_dir = tmp_path / "queue"
        qm1 = QueueManager(str(tmp_path))
        r1 = qm1.try_enqueue(10, "metadata", {"title": "Ten"})
        assert r1.enqueued is True
        dequeued1 = qm1.get_pending()
        assert dequeued1 is not None
        qm1.ack(dequeued1)

        r2 = qm1.try_enqueue(20, "metadata", {"title": "Twenty"})
        assert r2.enqueued is True

        # Insert an old acked row (> 7 days old) directly in SQLite
        db_path = str(queue_dir / "data.db")
        old_ts = time.time() - (8 * 86400)
        conn = sqlite3.connect(db_path)
        try:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
            ).fetchone()[0]
            conn.execute(
                f"INSERT INTO {table} (data, timestamp, status) VALUES (?, ?, 5)",
                (_jb({"scene_id": 999}), old_ts),
            )
            conn.commit()
        finally:
            conn.close()

        _last_prune_times.pop(db_path, None)

        # Fresh QueueManager (empty in-memory _pending_scene_ids) hits Tier 2 SQLite
        qm2 = QueueManager(str(tmp_path))
        with patch(
            "sync_queue.manager.get_queued_scene_statuses",
            wraps=__import__("sync_queue.operations", fromlist=["get_queued_scene_statuses"]).get_queued_scene_statuses,
        ) as spy_statuses:
            res_pending = qm2.try_enqueue(20, "metadata", {"title": "Twenty"})
            res_recent = qm2.try_enqueue(10, "metadata", {"title": "Ten"})

        assert res_pending.enqueued is False
        assert res_pending.reason == "already_pending"
        assert res_recent.enqueued is False
        assert res_recent.reason == "recently_completed"
        assert spy_statuses.call_count == 2  # 1 call per try_enqueue (not 2 per call)

        # Verify composite index and old acked row pruning
        conn = sqlite3.connect(db_path)
        try:
            indexes = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            ]
            assert any("status_timestamp" in idx for idx in indexes)
            remaining_old = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE status = 5 AND timestamp <= ?",
                (time.time() - 604800.0,),
            ).fetchone()[0]
            assert remaining_old == 0
        finally:
            conn.close()

        # Public get_queued_scene_ids signature preserved
        assert {10, 20}.issubset(get_queued_scene_ids(str(queue_dir)))


# ---------------------------------------------------------------------------
# M7: sync timestamps never overwrite a corrupt file
# ---------------------------------------------------------------------------

class TestSaveSyncTimestampM7:
    def test_corrupt_json_is_set_aside_not_overwritten(self, tmp_path):
        from sync_queue.operations import save_sync_timestamp, load_sync_timestamps

        ts_file = tmp_path / "sync_timestamps.json"
        ts_file.write_text("{corrupt json")

        with patch("sync_queue.operations.log_warn") as mock_warn:
            ok = save_sync_timestamp(str(tmp_path), scene_id=42, timestamp=1700000000.0)

        assert ok is True
        assert (tmp_path / "sync_timestamps.json.bad").read_text() == "{corrupt json"
        mock_warn.assert_called_once()
        assert (tmp_path / "sync_timestamps.json.lock").exists()
        assert load_sync_timestamps(str(tmp_path)) == {42: 1700000000.0}

    def test_saves_atomically_and_returns_true(self, tmp_path):
        from sync_queue.operations import save_sync_timestamp, load_sync_timestamps

        assert save_sync_timestamp(str(tmp_path), scene_id=1, timestamp=100.0) is True
        assert save_sync_timestamp(str(tmp_path), scene_id=2, timestamp=200.0) is True
        assert load_sync_timestamps(str(tmp_path)) == {1: 100.0, 2: 200.0}


# ---------------------------------------------------------------------------
# M8: DeadLetterQueue._get_connection always closes connection in finally
# ---------------------------------------------------------------------------

class TestDlqConnectionCloseM8:
    def test_connection_closed_even_on_exception(self, tmp_path):
        from sync_queue.dlq import DeadLetterQueue

        dlq = DeadLetterQueue(str(tmp_path))
        closed = []

        real_connect = sqlite3.connect

        def tracked_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            orig_close = conn.close

            class ConnProxy:
                def __getattr__(self, name):
                    return getattr(conn, name)

                def close(self):
                    closed.append(True)
                    return orig_close()

            return ConnProxy()

        with patch("sync_queue.dlq.sqlite3.connect", side_effect=tracked_connect):
            with pytest.raises(RuntimeError):
                with dlq._get_connection() as conn:
                    conn.execute("SELECT 1")
                    raise RuntimeError("mid-query error")

        assert closed == [True]


# ---------------------------------------------------------------------------
# M9: recover_outage_jobs deletes recovered entries from DLQ
# ---------------------------------------------------------------------------

class TestDlqRecoveryDeletesRecoveredM9:
    def test_recovered_entries_deleted_from_dlq(self, tmp_path):
        from sync_queue.dlq import DeadLetterQueue
        from sync_queue.dlq_recovery import get_dlq_entries_by_error_types, recover_outage_jobs

        dlq = DeadLetterQueue(str(tmp_path))
        dlq.add({"job_id": 1, "scene_id": 100, "update_type": "metadata", "data": {}}, RuntimeError("down"), 3)
        dlq.add({"job_id": 2, "scene_id": 200, "update_type": "metadata", "data": {}}, RuntimeError("down"), 3)

        entries = get_dlq_entries_by_error_types(dlq, ["RuntimeError"])
        assert len(entries) == 2

        mock_queue = MagicMock()
        mock_queue.path = str(tmp_path / "queue")
        mock_stash = MagicMock()
        # Scene 100 exists -> recovered & deleted; Scene 200 missing -> kept in DLQ
        mock_stash.find_scene.side_effect = lambda sid: {"id": sid} if sid == 100 else None

        with patch("sync_queue.dlq_recovery.check_plex_health", return_value=(True, 5.0)), \
             patch("sync_queue.dlq_recovery.get_queued_scene_ids", return_value=set()), \
             patch("sync_queue.dlq_recovery.enqueue"):
            result = recover_outage_jobs(
                entries, mock_queue, mock_stash, MagicMock(), str(tmp_path)
            )

        assert result.recovered == 1
        assert result.skipped_scene_missing == 1
        remaining = dlq.get_recent(limit=10)
        assert [r["scene_id"] for r in remaining] == [200]


# ---------------------------------------------------------------------------
# M10: log_progress writes to sys.stderr
# ---------------------------------------------------------------------------

class TestLogProgressStderrM10:
    def test_log_progress_writes_to_stderr_not_stdout(self, capsys):
        from shared.log import create_progress_logger

        log_progress = create_progress_logger()
        log_progress(0.5)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "\x01p\x020.5" in captured.err


# ---------------------------------------------------------------------------
# L2: on_scene_update coerces scene_id and parses ISO-8601 updated_at
# ---------------------------------------------------------------------------

class TestOnSceneUpdateL2:
    def test_coerces_string_scene_id_and_parses_iso_updated_at(self, tmp_path):
        from hooks.handlers import on_scene_update

        qm = MagicMock()
        # Last synced at 2024-01-15T12:00:00Z
        last_synced = 1705320000.0
        sync_timestamps = {42: last_synced}

        # Stash sends string scene_id and earlier ISO-8601 updated_at -> should skip
        skipped = on_scene_update(
            scene_id="42",
            update_data={"title": "Test", "updated_at": "2024-01-15T11:00:00Z"},
            queue_manager=qm,
            sync_timestamps=sync_timestamps,
            scan_already_checked=True,
        )
        assert skipped is False
        qm.try_enqueue.assert_not_called()

        # Newer ISO-8601 updated_at with defer_scene_fetch=True -> coerces scene_id to int 42
        qm.try_enqueue.return_value = SimpleNamespace(enqueued=True, job={}, reason=None)
        enqueued = on_scene_update(
            scene_id="42",
            update_data={"title": "Test", "updated_at": "2024-01-15T13:00:00+00:00"},
            queue_manager=qm,
            sync_timestamps=sync_timestamps,
            is_identification=True,
            scan_already_checked=True,
            defer_scene_fetch=True,
        )
        assert enqueued is True
        qm.try_enqueue.assert_called_once()
        assert qm.try_enqueue.call_args.args[0] == 42

    def test_invalid_scene_id_returns_false(self):
        from hooks.handlers import on_scene_update

        qm = MagicMock()
        assert on_scene_update(
            scene_id="not-an-int",
            update_data={"title": "Test"},
            queue_manager=qm,
            scan_already_checked=True,
        ) is False
        qm.try_enqueue.assert_not_called()
