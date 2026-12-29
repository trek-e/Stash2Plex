"""
SQLite database maintenance for Stash2Plex.

Prunes finished queue rows, old DLQ entries and stale cache data, then
compacts the SQLite files with a threshold-gated ``VACUUM``.

Safety rules:
- Only ever run from tasks, never from hooks.
- Takes ``data_dir/worker.lock`` non-blocking, so it never runs while a drain
  is in progress, and skips when other Stash2Plex processes are alive
  (Windows refuses ``VACUUM`` on files open elsewhere).
- Never deletes queue rows with status 0, 1 or 2 (pending / in progress).

The scheduler mirrors ``reconciliation.scheduler``: persisted JSON state,
written atomically under a file lock, checked on each task invocation.
"""

import json
import os
import tempfile
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

from shared.file_lock import lock_exclusive, lock_shared, unlock
from shared.log import create_logger

_, log_debug, log_info, log_warn, log_error = create_logger("Maintenance")

ACKED_RETENTION_SECS = 7 * 86400
DEFAULT_FAILED_RETENTION_DAYS = 30
DELETE_BATCH_SIZE = 5000

VACUUM_MIN_FREE_BYTES = 10 * 1024 * 1024
VACUUM_MIN_FREE_PCT = 25.0
VACUUM_DISK_HEADROOM_BYTES = 50 * 1024 * 1024
VACUUM_DISK_FACTOR = 1.2

# Minimum gap between attempts that did not complete (busy / skipped)
RETRY_AFTER_SKIP_SECS = 3600


@dataclass
class MaintenanceResult:
    """Outcome of one maintenance run."""
    ran: bool = False
    skipped_reason: str = ""
    pruned_acked: int = 0
    pruned_failed: int = 0
    pruned_dlq: int = 0
    orphan_dirs_removed: int = 0
    vacuumed: list = field(default_factory=list)       # e.g. ['queue/data.db']
    vacuum_skipped: dict = field(default_factory=dict)  # name -> reason
    bytes_reclaimed: int = 0
    errors: list = field(default_factory=list)

    def summary(self) -> str:
        if not self.ran:
            return f"Database maintenance skipped: {self.skipped_reason}"
        vac = ", ".join(self.vacuumed) if self.vacuumed else "no"
        return (
            f"Database maintenance complete: pruned acked={self.pruned_acked}, "
            f"failed={self.pruned_failed}, dlq={self.pruned_dlq}; "
            f"orphan cache dirs removed={self.orphan_dirs_removed}; "
            f"VACUUM: {vac}; reclaimed {self.bytes_reclaimed / (1024 * 1024):.2f} MB"
        )


@dataclass
class MaintenanceState:
    """Persisted state for maintenance scheduling."""
    last_run_time: float = 0.0       # last completed run
    last_attempt_time: float = 0.0   # last claim (completed or not)
    run_count: int = 0
    last_summary: str = ""


class MaintenanceScheduler:
    """Check-on-invocation scheduler persisted in maintenance_state.json."""

    STATE_FILE = 'maintenance_state.json'

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.state_path = os.path.join(data_dir, self.STATE_FILE)
        self.lock_path = self.state_path + '.lock'

    def _read_unlocked(self) -> MaintenanceState:
        try:
            if os.path.exists(self.state_path):
                with open(self.state_path, 'r') as f:
                    return MaintenanceState(**json.load(f))
        except (json.JSONDecodeError, TypeError, KeyError, OSError) as e:
            log_debug(f"Failed to load maintenance state, using defaults: {e}")
        return MaintenanceState()

    def _write_unlocked(self, state: MaintenanceState) -> None:
        _atomic_write_json(self.state_path, asdict(state))

    def load_state(self) -> MaintenanceState:
        try:
            if not os.path.exists(self.state_path):
                return MaintenanceState()
            with open(self.lock_path, 'a+') as lock_file:
                lock_shared(lock_file)
                try:
                    return self._read_unlocked()
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to load maintenance state, using defaults: {e}")
        return MaintenanceState()

    def save_state(self, state: MaintenanceState) -> None:
        try:
            with open(self.lock_path, 'a+') as lock_file:
                lock_exclusive(lock_file)
                try:
                    self._write_unlocked(state)
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to save maintenance state: {e}")

    @staticmethod
    def _due(state: MaintenanceState, interval_days: int, now: float) -> bool:
        if interval_days <= 0:
            return False
        if now - state.last_run_time < interval_days * 86400:
            return False
        if now - state.last_attempt_time < RETRY_AFTER_SKIP_SECS:
            return False
        return True

    def is_due(self, interval_days: int, now: Optional[float] = None) -> bool:
        """True when an automatic run is due (0 days = manual only)."""
        if interval_days <= 0:
            return False
        return self._due(self.load_state(), interval_days, now if now is not None else time.time())

    def claim_if_due(self, interval_days: int, now: Optional[float] = None) -> bool:
        """Atomically check and claim a run so concurrent processes don't both run."""
        if interval_days <= 0:
            return False
        now = now if now is not None else time.time()
        try:
            with open(self.lock_path, 'a+') as lock_file:
                lock_exclusive(lock_file)
                try:
                    state = self._read_unlocked()
                    if not self._due(state, interval_days, now):
                        return False
                    state.last_attempt_time = now
                    self._write_unlocked(state)
                    return True
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to claim maintenance run: {e}")
            return False

    def record_result(self, result: MaintenanceResult, now: Optional[float] = None) -> None:
        """Record a finished run. Only completed runs advance last_run_time."""
        now = now if now is not None else time.time()
        try:
            with open(self.lock_path, 'a+') as lock_file:
                lock_exclusive(lock_file)
                try:
                    state = self._read_unlocked()
                    state.last_attempt_time = now
                    state.last_summary = result.summary()
                    if result.ran:
                        state.last_run_time = now
                        state.run_count += 1
                    self._write_unlocked(state)
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to record maintenance result: {e}")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _db_footprint(db_path: str) -> int:
    """Size of a SQLite file plus its WAL/SHM sidecars."""
    total = 0
    for suffix in ('', '-wal', '-shm'):
        try:
            total += os.path.getsize(db_path + suffix)
        except OSError:
            pass
    return total


def _prune_queue_db(queue_db: str, failed_retention_days: int, now: float, result: MaintenanceResult) -> None:
    """Batched delete of old acked (5) and ack_failed (9) rows. Never touches 0/1/2."""
    conn = sqlite3.connect(queue_db, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
        ).fetchone()
        if not row:
            return
        table = row[0]
        if not re.fullmatch(r'ack_queue_[A-Za-z0-9_]+', table):
            log_warn(f"Refusing to prune unexpected table name: {table!r}")
            return
        rules = (
            (5, now - ACKED_RETENTION_SECS, 'pruned_acked'),
            (9, now - failed_retention_days * 86400, 'pruned_failed'),
        )
        for status, cutoff, attr in rules:
            while True:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN ("
                    f"SELECT rowid FROM {table} WHERE status = ? AND timestamp <= ? LIMIT ?)",
                    (status, cutoff, DELETE_BATCH_SIZE),
                )
                deleted = cur.rowcount
                conn.commit()
                setattr(result, attr, getattr(result, attr) + deleted)
                if deleted < DELETE_BATCH_SIZE:
                    break
    finally:
        conn.close()


def _prune_dlq(data_dir: str, retention_days: int, result: MaintenanceResult) -> None:
    if not os.path.exists(os.path.join(data_dir, 'dlq.db')):
        return
    from sync_queue.dlq import DeadLetterQueue
    dlq = DeadLetterQueue(data_dir)
    before = dlq.get_count()
    dlq.delete_older_than(retention_days)
    result.pruned_dlq += max(0, before - dlq.get_count())


def _trim_caches(data_dir: str) -> None:
    """expire() + cull() the diskcache stores that already exist."""
    from plex.cache import PlexCache, MatchCache
    for cls, sub in ((PlexCache, 'cache'), (MatchCache, 'match_cache')):
        if not os.path.exists(os.path.join(data_dir, sub, 'cache.db')):
            continue
        cache = cls(data_dir)
        try:
            if cls is PlexCache:
                cache._cache.expire()
            cache._cache.cull()
        finally:
            cache.close()


def _remove_orphan_cache_dirs(data_dir: str, result: MaintenanceResult) -> None:
    """Delete pre-v1.6.18 double-nested cache directories."""
    for sub in (os.path.join('cache', 'cache'), os.path.join('cache', 'match_cache')):
        path = os.path.join(data_dir, sub)
        if os.path.islink(path) or not os.path.isdir(path):
            continue
        # Containment: parent 'cache' dir must not be a symlink and the
        # resolved target must be strictly inside the resolved data_dir.
        if os.path.islink(os.path.join(data_dir, 'cache')):
            continue
        real_root = os.path.realpath(data_dir)
        real_target = os.path.realpath(path)
        if real_target == real_root or not real_target.startswith(real_root + os.sep):
            continue
        shutil.rmtree(real_target)
        result.orphan_dirs_removed += 1


def _maybe_vacuum(db_path: str, name: str, force: bool, result: MaintenanceResult) -> None:
    """Checkpoint WAL, then VACUUM if the freelist is big enough and disk allows."""
    if not os.path.exists(db_path):
        return
    before = _db_footprint(db_path)
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        free_bytes = freelist * page_size
        free_pct = (freelist / pages * 100.0) if pages else 0.0

        if not force and not (free_bytes >= VACUUM_MIN_FREE_BYTES and free_pct >= VACUUM_MIN_FREE_PCT):
            result.vacuum_skipped[name] = "below threshold"
            return
        if freelist == 0 and force:
            result.vacuum_skipped[name] = "nothing to reclaim"
            return

        db_size = os.path.getsize(db_path)
        free_disk = shutil.disk_usage(os.path.dirname(db_path)).free
        needed = VACUUM_DISK_FACTOR * db_size + VACUUM_DISK_HEADROOM_BYTES
        if free_disk < needed:
            log_warn(
                f"Skipping VACUUM of {name}: {free_disk / (1024 * 1024):.0f} MB free, "
                f"need {needed / (1024 * 1024):.0f} MB"
            )
            result.vacuum_skipped[name] = "low disk space"
            return

        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result.vacuumed.append(name)
    finally:
        conn.close()
    result.bytes_reclaimed += max(0, before - _db_footprint(db_path))


def _guard_allows(data_dir: str, process_guard) -> bool:
    """True when no *other* Stash2Plex process is alive.

    A manual task already holds its own ProcessGuard slot (taken at startup in
    Stash2Plex.py), which live_count() also counts, so allow exactly that one.
    """
    from sync_queue.process_guard import ProcessGuard
    allowed = 0
    guard = process_guard
    if guard is None:
        guard = ProcessGuard(data_dir)
    elif getattr(guard, '_held_fd', None) is not None:
        allowed = 1
    try:
        return guard.live_count() <= allowed
    except Exception as e:
        log_debug(f"ProcessGuard check failed ({e}); treating as busy")
        return False


def run_db_maintenance(
    data_dir: str,
    dlq_retention_days: int = DEFAULT_FAILED_RETENTION_DAYS,
    queue_manager=None,
    process_guard=None,
    force_vacuum: bool = False,
    now: Optional[float] = None,
) -> MaintenanceResult:
    """Run one maintenance pass. Never raises; failures land in result.errors."""
    result = MaintenanceResult()
    now = now if now is not None else time.time()
    lock_fd = None
    try:
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
        lock_fd = open(os.path.join(data_dir, 'worker.lock'), 'a+')
        if not lock_exclusive(lock_fd, blocking=False):
            result.skipped_reason = "queue is being drained by another process"
            return result
        if not _guard_allows(data_dir, process_guard):
            result.skipped_reason = "other Stash2Plex processes are running"
            return result

        if queue_manager is not None:
            try:
                queue_manager.shutdown()
                queue = queue_manager.get_queue()
                close = getattr(queue, 'close', None)
                if callable(close):
                    close()
            except Exception as e:
                log_debug(f"Queue release before maintenance: {e}")

        result.ran = True
        steps = []
        queue_db = os.path.join(data_dir, 'queue', 'data.db')
        if os.path.exists(queue_db):
            steps.append(('queue prune', lambda: _prune_queue_db(queue_db, dlq_retention_days, now, result)))
        steps += [
            ('dlq prune', lambda: _prune_dlq(data_dir, dlq_retention_days, result)),
            ('cache trim', lambda: _trim_caches(data_dir)),
            ('orphan cleanup', lambda: _remove_orphan_cache_dirs(data_dir, result)),
            ('queue vacuum', lambda: _maybe_vacuum(queue_db, 'queue/data.db', force_vacuum, result)),
            ('dlq vacuum', lambda: _maybe_vacuum(os.path.join(data_dir, 'dlq.db'), 'dlq.db', force_vacuum, result)),
        ]
        for label, step in steps:
            try:
                step()
            except Exception as e:
                msg = f"{label} failed: {e}"
                log_warn(msg)
                result.errors.append(msg)
        log_info(result.summary())
        return result
    except Exception as e:
        result.errors.append(str(e))
        if not result.ran:
            result.skipped_reason = f"error: {e}"
        log_error(f"Database maintenance error: {e}")
        return result
    finally:
        if lock_fd is not None:
            try:
                unlock(lock_fd)
            finally:
                lock_fd.close()


__all__ = ['MaintenanceResult', 'MaintenanceState', 'MaintenanceScheduler', 'run_db_maintenance']


def _atomic_write_json(path: str, data, indent: int = 2) -> None:
    """Write JSON atomically via an unpredictable mkstemp file (0o600) + os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=indent)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
