"""Tests for sync_queue.maintenance (SQLite database maintenance)."""
import os
import json
import sqlite3
import time
from collections import namedtuple
from unittest.mock import MagicMock

import pytest

from shared.file_lock import lock_exclusive, unlock
from sync_queue import maintenance
from sync_queue.maintenance import (
    MaintenanceResult,
    MaintenanceScheduler,
    MaintenanceState,
    run_db_maintenance,
)
from sync_queue.process_guard import ProcessGuard


def _jb(obj):
    """Serialize a job as JSON bytes (matches production storage format)."""
    return json.dumps(obj).encode('utf-8')

DAY = 86400
NOW = 2_000_000_000.0


def make_queue_db(data_dir, rows):
    """rows: list of (status, age_days)."""
    qdir = os.path.join(data_dir, 'queue')
    os.makedirs(qdir, exist_ok=True)
    conn = sqlite3.connect(os.path.join(qdir, 'data.db'))
    try:
        conn.execute(
            "CREATE TABLE ack_queue_default (_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "data BLOB, timestamp FLOAT, status INTEGER)"
        )
        conn.executemany(
            "INSERT INTO ack_queue_default (data, timestamp, status) VALUES (?, ?, ?)",
            [(_jb({'scene_id': i}), NOW - age * DAY, st) for i, (st, age) in enumerate(rows)],
        )
        conn.commit()
    finally:
        conn.close()


def status_counts(data_dir):
    conn = sqlite3.connect(os.path.join(data_dir, 'queue', 'data.db'))
    try:
        return dict(conn.execute("SELECT status, COUNT(*) FROM ack_queue_default GROUP BY status"))
    finally:
        conn.close()


@pytest.fixture
def data_dir(tmp_path):
    return str(tmp_path)


# ---------------------------------------------------------------------------
# Pruning
# ---------------------------------------------------------------------------

def test_prunes_old_acked_and_failed_but_preserves_live_rows(data_dir):
    make_queue_db(data_dir, [
        (0, 100), (1, 100), (2, 100),          # live rows, however old
        (5, 8), (5, 1),                        # acked: old pruned, recent kept
        (9, 31), (9, 10),                      # failed: >30d pruned, recent kept
    ])
    result = run_db_maintenance(data_dir, dlq_retention_days=30, now=NOW)
    assert result.ran
    assert result.pruned_acked == 1
    assert result.pruned_failed == 1
    assert status_counts(data_dir) == {0: 1, 1: 1, 2: 1, 5: 1, 9: 1}


def test_failed_rows_follow_retention_days(data_dir):
    make_queue_db(data_dir, [(9, 5), (9, 2)])
    result = run_db_maintenance(data_dir, dlq_retention_days=3, now=NOW)
    assert result.pruned_failed == 1
    assert status_counts(data_dir) == {9: 1}


def test_batched_delete_handles_more_than_one_batch(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'DELETE_BATCH_SIZE', 10)
    make_queue_db(data_dir, [(5, 20)] * 25 + [(5, 1)] * 3 + [(0, 50)] * 10)
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.pruned_acked == 25
    assert status_counts(data_dir) == {5: 3, 0: 10}


def test_exact_multiple_of_batch_size_terminates(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'DELETE_BATCH_SIZE', 5)
    make_queue_db(data_dir, [(5, 20)] * 10)
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.pruned_acked == 10


def test_queue_db_without_table_is_ok(data_dir):
    os.makedirs(os.path.join(data_dir, 'queue'))
    sqlite3.connect(os.path.join(data_dir, 'queue', 'data.db')).close()
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.ran and result.errors == []


def test_missing_databases_is_a_clean_noop(data_dir):
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.ran
    assert result.errors == []
    assert result.vacuumed == []


def test_dlq_pruned(data_dir):
    from sync_queue.dlq import DeadLetterQueue
    dlq = DeadLetterQueue(data_dir)
    for i in range(3):
        dlq.add({'scene_id': i, 'pending_file': 'x'}, ValueError("boom"), 1)
    conn = sqlite3.connect(os.path.join(data_dir, 'dlq.db'))
    try:
        conn.execute("UPDATE dead_letters SET failed_at = datetime('now', '-40 days') WHERE scene_id < 2")
        conn.commit()
    finally:
        conn.close()
    result = run_db_maintenance(data_dir, dlq_retention_days=30)
    assert result.pruned_dlq == 2
    assert dlq.get_count() == 1


def test_step_failure_is_recorded_and_other_steps_still_run(data_dir, monkeypatch):
    make_queue_db(data_dir, [(5, 20)])

    def boom(*a, **k):
        raise RuntimeError("dlq broke")

    monkeypatch.setattr(maintenance, '_prune_dlq', boom)
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.ran
    assert result.pruned_acked == 1
    assert any('dlq broke' in e for e in result.errors)


# ---------------------------------------------------------------------------
# Caches and orphans
# ---------------------------------------------------------------------------

def test_caches_trimmed_and_closed(data_dir):
    from plex.cache import PlexCache, MatchCache
    pc = PlexCache(data_dir)
    pc._cache.set('k', 'v', expire=0.01)
    pc.close()
    mc = MatchCache(data_dir)
    mc.close()
    time.sleep(0.05)
    result = run_db_maintenance(data_dir)
    assert result.ran and result.errors == []


def test_orphan_cache_dirs_removed(data_dir):
    for sub in ('cache/cache', 'cache/match_cache'):
        d = os.path.join(data_dir, sub)
        os.makedirs(d)
        with open(os.path.join(d, 'cache.db'), 'w') as f:
            f.write('x')
    live = os.path.join(data_dir, 'match_cache')
    os.makedirs(live)
    result = run_db_maintenance(data_dir)
    assert result.orphan_dirs_removed == 2
    assert not os.path.exists(os.path.join(data_dir, 'cache', 'cache'))
    assert not os.path.exists(os.path.join(data_dir, 'cache', 'match_cache'))
    assert os.path.isdir(live)


# ---------------------------------------------------------------------------
# VACUUM
# ---------------------------------------------------------------------------

def bloat_dlq(data_dir, rows=400):
    """Create dlq.db with a large freelist."""
    conn = sqlite3.connect(os.path.join(data_dir, 'dlq.db'))
    try:
        conn.execute("CREATE TABLE dead_letters (id INTEGER PRIMARY KEY, failed_at TEXT, blob BLOB)")
        conn.executemany(
            "INSERT INTO dead_letters (failed_at, blob) VALUES ('2000-01-01', ?)",
            [(b'x' * 4000,) for _ in range(rows)],
        )
        conn.commit()
        conn.execute("DELETE FROM dead_letters")
        conn.commit()
    finally:
        conn.close()


def test_vacuum_runs_above_threshold(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'VACUUM_MIN_FREE_BYTES', 100 * 1024)
    bloat_dlq(data_dir)
    size_before = os.path.getsize(os.path.join(data_dir, 'dlq.db'))
    result = run_db_maintenance(data_dir)
    assert 'dlq.db' in result.vacuumed
    assert os.path.getsize(os.path.join(data_dir, 'dlq.db')) < size_before
    assert result.bytes_reclaimed > 0


def test_vacuum_skipped_below_threshold(data_dir):
    bloat_dlq(data_dir)  # ~1.6 MB free < default 10 MB
    result = run_db_maintenance(data_dir)
    assert result.vacuumed == []
    assert result.vacuum_skipped['dlq.db'] == 'below threshold'


def test_vacuum_requires_percentage_too(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'VACUUM_MIN_FREE_BYTES', 1)
    monkeypatch.setattr(maintenance, 'VACUUM_MIN_FREE_PCT', 50.0)
    make_queue_db(data_dir, [(0, 1)] * 200)
    result = run_db_maintenance(data_dir, now=NOW)
    assert result.vacuumed == []


def test_force_vacuum_bypasses_threshold(data_dir):
    bloat_dlq(data_dir)
    result = run_db_maintenance(data_dir, force_vacuum=True)
    assert 'dlq.db' in result.vacuumed


def test_force_vacuum_nothing_to_reclaim(data_dir):
    make_queue_db(data_dir, [(0, 1)])
    result = run_db_maintenance(data_dir, force_vacuum=True, now=NOW)
    assert result.vacuum_skipped['queue/data.db'] == 'nothing to reclaim'


def test_vacuum_skipped_on_low_disk(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'VACUUM_MIN_FREE_BYTES', 100 * 1024)
    bloat_dlq(data_dir)
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(maintenance.shutil, 'disk_usage', lambda p: usage(10, 10, 1024))
    result = run_db_maintenance(data_dir)
    assert result.vacuumed == []
    assert result.vacuum_skipped['dlq.db'] == 'low disk space'


def test_disk_guard_formula(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, 'VACUUM_MIN_FREE_BYTES', 100 * 1024)
    bloat_dlq(data_dir)
    db_size = os.path.getsize(os.path.join(data_dir, 'dlq.db'))
    needed = int(1.2 * db_size + 50 * 1024 * 1024)
    usage = namedtuple('usage', 'total used free')
    monkeypatch.setattr(maintenance.shutil, 'disk_usage', lambda p: usage(0, 0, needed + 1))
    assert 'dlq.db' in run_db_maintenance(data_dir).vacuumed


# ---------------------------------------------------------------------------
# Locking / concurrency
# ---------------------------------------------------------------------------

def test_skips_when_worker_lock_held(data_dir):
    make_queue_db(data_dir, [(5, 20)])
    holder = open(os.path.join(data_dir, 'worker.lock'), 'w')
    try:
        assert lock_exclusive(holder, blocking=False)
        result = run_db_maintenance(data_dir, now=NOW)
    finally:
        unlock(holder)
        holder.close()
    assert not result.ran
    assert 'drained' in result.skipped_reason
    assert status_counts(data_dir) == {5: 1}  # untouched


def test_releases_worker_lock_after_run(data_dir):
    run_db_maintenance(data_dir)
    probe = open(os.path.join(data_dir, 'worker.lock'), 'a+')
    try:
        assert lock_exclusive(probe, blocking=False)
    finally:
        unlock(probe)
        probe.close()


def test_skips_when_other_process_slot_live(data_dir):
    other = ProcessGuard(data_dir, max_processes=3)
    assert other.acquire()
    try:
        result = run_db_maintenance(data_dir)
    finally:
        other.release()
    assert not result.ran
    assert 'processes' in result.skipped_reason


def test_own_process_guard_slot_does_not_self_block(data_dir):
    own = ProcessGuard(data_dir, max_processes=3)
    assert own.acquire()
    try:
        result = run_db_maintenance(data_dir, process_guard=own)
    finally:
        own.release()
    assert result.ran


def test_own_slot_plus_another_live_slot_still_skips(data_dir):
    own = ProcessGuard(data_dir, max_processes=3)
    other = ProcessGuard(data_dir, max_processes=3)
    assert own.acquire() and other.acquire()
    try:
        result = run_db_maintenance(data_dir, process_guard=own)
    finally:
        own.release()
        other.release()
    assert not result.ran


def test_guard_error_treated_as_busy(data_dir):
    guard = MagicMock()
    guard._held_fd = None
    guard.live_count.side_effect = RuntimeError("nope")
    result = run_db_maintenance(data_dir, process_guard=guard)
    assert not result.ran


def test_queue_manager_shutdown_called(data_dir):
    qm = MagicMock()
    result = run_db_maintenance(data_dir, queue_manager=qm)
    qm.shutdown.assert_called_once()
    qm.get_queue.return_value.close.assert_called_once()
    assert result.ran


def test_queue_manager_shutdown_error_ignored(data_dir):
    qm = MagicMock()
    qm.shutdown.side_effect = RuntimeError("x")
    assert run_db_maintenance(data_dir, queue_manager=qm).ran


def test_unexpected_error_never_raises(data_dir, monkeypatch):
    monkeypatch.setattr(maintenance, '_guard_allows', lambda *a: (_ for _ in ()).throw(OSError("bad")))
    result = run_db_maintenance(data_dir)
    assert not result.ran
    assert 'bad' in result.skipped_reason


# ---------------------------------------------------------------------------
# Result summary
# ---------------------------------------------------------------------------

def test_summary_text():
    skipped = MaintenanceResult(skipped_reason="busy")
    assert "skipped: busy" in skipped.summary()
    ran = MaintenanceResult(ran=True, pruned_acked=3, pruned_failed=2, pruned_dlq=1,
                            vacuumed=['dlq.db'], bytes_reclaimed=2 * 1024 * 1024)
    text = ran.summary()
    assert "acked=3" in text and "failed=2" in text and "dlq=1" in text
    assert "dlq.db" in text and "2.00 MB" in text
    assert "VACUUM: no" in MaintenanceResult(ran=True).summary()


# ---------------------------------------------------------------------------
# Scheduler cadence
# ---------------------------------------------------------------------------

def test_scheduler_first_run_is_due(data_dir):
    assert MaintenanceScheduler(data_dir).is_due(7, now=NOW)


def test_scheduler_zero_is_manual_only(data_dir):
    s = MaintenanceScheduler(data_dir)
    assert not s.is_due(0, now=NOW)
    assert not s.claim_if_due(0, now=NOW)


def test_scheduler_not_due_within_interval(data_dir):
    s = MaintenanceScheduler(data_dir)
    s.record_result(MaintenanceResult(ran=True), now=NOW)
    assert not s.is_due(7, now=NOW + 6 * DAY)
    assert s.is_due(7, now=NOW + 7 * DAY)


def test_claim_if_due_is_exclusive(data_dir):
    a, b = MaintenanceScheduler(data_dir), MaintenanceScheduler(data_dir)
    assert a.claim_if_due(7, now=NOW)
    assert not b.claim_if_due(7, now=NOW + 10)


def test_skipped_run_retries_after_an_hour_not_a_week(data_dir):
    s = MaintenanceScheduler(data_dir)
    assert s.claim_if_due(7, now=NOW)
    s.record_result(MaintenanceResult(skipped_reason="busy"), now=NOW)
    state = s.load_state()
    assert state.last_run_time == 0.0 and state.run_count == 0
    assert not s.is_due(7, now=NOW + 60)
    assert s.is_due(7, now=NOW + 3601)


def test_record_result_persists_summary_and_count(data_dir):
    s = MaintenanceScheduler(data_dir)
    s.record_result(MaintenanceResult(ran=True, pruned_acked=4), now=NOW)
    state = MaintenanceScheduler(data_dir).load_state()
    assert state.run_count == 1
    assert state.last_run_time == NOW
    assert "acked=4" in state.last_summary
    assert os.path.exists(os.path.join(data_dir, 'maintenance_state.json'))
    assert not os.path.exists(os.path.join(data_dir, 'maintenance_state.json.tmp'))


def test_corrupt_state_falls_back_to_defaults(data_dir):
    with open(os.path.join(data_dir, 'maintenance_state.json'), 'w') as f:
        f.write('{not json')
    s = MaintenanceScheduler(data_dir)
    assert s.load_state() == MaintenanceState()
    assert s.is_due(7, now=NOW)


def test_unreadable_state_dir_is_safe(tmp_path):
    s = MaintenanceScheduler(str(tmp_path / 'missing' / 'dir'))
    assert s.load_state() == MaintenanceState()
    assert s.claim_if_due(7, now=NOW) is False
    s.save_state(MaintenanceState())
    s.record_result(MaintenanceResult(ran=True))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (None, 7), ("", 7), (0, 0), (30, 30), ("14", 14), (-5, 0), (999, 365),
    ("abc", 7), (True, 7), (float('nan'), 7), (3.6, 4),
])
def test_config_db_maintenance_interval(raw, expected):
    from validation.config import validate_config
    cfg, err = validate_config({
        "plex_url": "http://localhost:32400",
        "plex_token": "test-token-1234",
        "db_maintenance_interval_days": raw,
    })
    assert err is None
    assert cfg.db_maintenance_interval_days == expected


def test_config_default_interval():
    from validation.config import validate_config
    cfg, err = validate_config({"plex_url": "http://localhost:32400", "plex_token": "test-token-1234"})
    assert cfg.db_maintenance_interval_days == 7


# ---------------------------------------------------------------------------
# Stash2Plex.py wiring
# ---------------------------------------------------------------------------

def test_db_maintenance_is_management_mode_and_dispatched():
    import Stash2Plex
    assert 'db_maintenance' in Stash2Plex._MANAGEMENT_HANDLERS
    assert 'db_maintenance' not in Stash2Plex._DB_MAINTENANCE_PIGGYBACK_MODES
    assert 'process_queue' in Stash2Plex._DB_MAINTENANCE_PIGGYBACK_MODES


def test_handle_db_maintenance_stops_worker_and_records(data_dir):
    from unittest.mock import patch
    import Stash2Plex
    worker, sched = MagicMock(), MagicMock()
    cfg = MagicMock(dlq_retention_days=12)
    with patch("Stash2Plex.config", cfg), patch("Stash2Plex.worker", worker), \
         patch("Stash2Plex.queue_manager", None), patch("Stash2Plex._process_guard", None), \
         patch("Stash2Plex.get_plugin_data_dir", return_value=data_dir):
        result = Stash2Plex.handle_db_maintenance(scheduler=sched)
    worker.stop.assert_called_once()
    assert result.ran
    sched.record_result.assert_called_once_with(result)


def test_maybe_run_db_maintenance_respects_interval(data_dir):
    from unittest.mock import patch
    import Stash2Plex
    cfg = MagicMock(db_maintenance_interval_days=0)
    with patch("Stash2Plex.config", cfg), patch("Stash2Plex.handle_db_maintenance") as h, \
         patch("Stash2Plex.get_plugin_data_dir", return_value=data_dir):
        Stash2Plex.maybe_run_db_maintenance()
        h.assert_not_called()
        cfg.db_maintenance_interval_days = 7
        Stash2Plex.maybe_run_db_maintenance()
        h.assert_called_once()
        h.reset_mock()
        Stash2Plex.maybe_run_db_maintenance()  # claimed already -> not due
        h.assert_not_called()
