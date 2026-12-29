"""
Queue operations for job lifecycle management.

Stateless operations that work on queue instance passed in.
"""

import itertools
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

from shared.file_lock import lock_exclusive, unlock
from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("Queue")

_TABLE_NAME_RE = re.compile(r'ack_queue_[A-Za-z0-9_]+')


def _safe_table_name(name: str) -> str:
    """Validate a table name before interpolating it into SQL."""
    if not isinstance(name, str) or not re.fullmatch(_TABLE_NAME_RE, name):
        raise ValueError(f"Unsafe queue table name: {name!r}")
    return name


# Simple counter for job IDs (resets on restart, used for log correlation only)
_job_counter = itertools.count(1)

# Throttle periodic pruning of old acked rows per queue db_path
_PRUNE_INTERVAL_SECS = 60.0
_last_prune_times: dict[str, float] = {}

try:
    from persistqueue.sqlackqueue import SQLiteAckQueue as _SQLiteAckQueue
    from persistqueue.exceptions import Empty
except ImportError:
    _SQLiteAckQueue = None
    from queue import Empty  # fallback for tests


@dataclass
class EnqueueResult:
    """Result from QueueManager.try_enqueue().

    Attributes:
        enqueued: True if job was added to the queue.
        job: The enqueued job dict, or None if skipped.
        reason: None if enqueued; "already_pending" or "recently_completed" if skipped.
    """
    enqueued: bool
    job: Optional[dict]
    reason: Optional[str]


def enqueue(queue: 'persistqueue.SQLiteAckQueue', scene_id: int, update_type: str, data: dict) -> dict:
    """
    Enqueue a sync job.

    Args:
        queue: SQLiteAckQueue instance
        scene_id: Stash scene ID
        update_type: Type of update (e.g., "metadata", "image")
        data: Metadata to sync to Plex

    Returns:
        The enqueued job dict

    Example:
        >>> from persistqueue import SQLiteAckQueue
        >>> queue = SQLiteAckQueue('/tmp/queue')
        >>> job = enqueue(queue, scene_id=123, update_type='metadata',
        ...               data={'title': 'Example Scene'})
        >>> print(job['scene_id'])
        123
    """
    job = {
        'job_id': next(_job_counter),
        'scene_id': scene_id,
        'update_type': update_type,
        'data': data,
        'enqueued_at': time.time(),
        'job_key': f"scene_{scene_id}"
    }

    queue.put(job)
    log_trace(f"Enqueued sync job for scene {scene_id}")

    return job


def get_pending(queue: 'persistqueue.SQLiteAckQueue', timeout: float = 0) -> Optional[dict]:
    """
    Get next pending job from queue.

    Args:
        queue: SQLiteAckQueue instance
        timeout: Seconds to wait for job (0 = non-blocking)

    Returns:
        Job dict or None if timeout/empty
    """
    try:
        job = queue.get(timeout=timeout)
        return job
    except Empty:
        return None


def ack_job(queue: 'persistqueue.SQLiteAckQueue', job: dict):
    """
    Acknowledge successful job completion.

    Args:
        queue: SQLiteAckQueue instance
        job: Job dict from get_pending
    """
    queue.ack(job)
    jid = job.get('job_id', '?')
    log_trace(f"Job {jid} completed")


def nack_job(queue: 'persistqueue.SQLiteAckQueue', job: dict):
    """
    Return job to queue for retry.

    Args:
        queue: SQLiteAckQueue instance
        job: Job dict from get_pending
    """
    queue.nack(job)
    jid = job.get('job_id', '?')
    log_trace(f"Job {jid} returned to queue for retry")


def fail_job(queue: 'persistqueue.SQLiteAckQueue', job: dict):
    """
    Mark job as permanently failed.

    Args:
        queue: SQLiteAckQueue instance
        job: Job dict from get_pending
    """
    queue.ack_failed(job)
    jid = job.get('job_id', '?')
    log_debug(f"Job {jid} marked as failed")


def get_stats(queue_path: str) -> dict:
    """
    Get queue statistics by status.

    Queries SQLite database directly for status counts.

    Args:
        queue_path: Path to queue directory (contains data.db)

    Returns:
        Dict with status counts: {
            'pending': int,
            'in_progress': int,
            'completed': int,
            'failed': int
        }

    Status codes from persist-queue AckStatus enum:
        0 = inited
        1 = ready (pending)
        2 = unack (in_progress)
        5 = acked (completed)
        9 = ack_failed (failed)
    """
    db_path = os.path.join(queue_path, 'data.db')

    # Return zeros if database doesn't exist yet
    if not os.path.exists(db_path):
        return {
            'pending': 0,
            'in_progress': 0,
            'completed': 0,
            'failed': 0
        }

    conn = sqlite3.connect(db_path)
    try:
        # Find the ack_queue table (persist-queue uses ack_queue_default by default)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
        )
        table = cursor.fetchone()
        if not table:
            # Table doesn't exist yet (no jobs enqueued)
            return {
                'pending': 0,
                'in_progress': 0,
                'completed': 0,
                'failed': 0
            }

        table_name = _safe_table_name(table[0])

        cursor = conn.execute(f'''
            SELECT status, COUNT(*) as count
            FROM {table_name}
            GROUP BY status
        ''')

        stats = {
            'pending': 0,
            'in_progress': 0,
            'completed': 0,
            'failed': 0
        }

        for row in cursor:
            status_code = row[0]
            count = row[1]

            # Map status codes to categories
            # 0 and 1 are both "pending" (ready to process)
            if status_code in (0, 1):
                stats['pending'] += count
            elif status_code == 2:
                stats['in_progress'] += count
            elif status_code == 5:
                stats['completed'] += count
            elif status_code == 9:
                stats['failed'] += count

        return stats

    finally:
        conn.close()


def resume_orphaned_items(queue_path: str) -> int:
    """
    Reset orphaned in-progress items (status=2) back to pending (status=1).

    Called once by the process that wins the worker lock. Since auto_resume is
    disabled (to avoid cross-process race conditions), this handles the case
    where a previous process was killed mid-processing, leaving items stuck
    in unack state.

    Args:
        queue_path: Path to queue directory (contains data.db)

    Returns:
        Number of items resumed
    """
    db_path = os.path.join(queue_path, 'data.db')
    if not os.path.exists(db_path):
        return 0

    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
        )
        table = cursor.fetchone()
        if not table:
            return 0

        table_name = _safe_table_name(table[0])
        cursor = conn.execute(
            f"UPDATE {table_name} SET status = 1 WHERE status = 2"
        )
        resumed = cursor.rowcount
        conn.commit()
        if resumed > 0:
            log_info(f"Resumed {resumed} orphaned in-progress item(s) from prior session")
        return resumed
    finally:
        conn.close()


def clear_pending_items(queue_path: str) -> int:
    """
    Clear all pending and stale in-progress items from queue.

    Deletes items with status 0 (inited), 1 (ready), or 2 (unack/in-progress).
    Status 2 items are from previous sessions where the worker was killed
    mid-processing — they would be auto-resumed and reprocessed otherwise.
    Does NOT delete completed (5) or failed (9) items.

    Args:
        queue_path: Path to queue directory (contains data.db)

    Returns:
        Number of items deleted
    """
    db_path = os.path.join(queue_path, 'data.db')

    if not os.path.exists(db_path):
        return 0

    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
        )
        table = cursor.fetchone()
        if not table:
            return 0

        table_name = _safe_table_name(table[0])
        cursor = conn.execute(
            f"DELETE FROM {table_name} WHERE status IN (0, 1, 2)"
        )
        deleted = cursor.rowcount
        conn.commit()
        return deleted
    finally:
        conn.close()


def get_queued_scene_statuses(
    queue_path: str,
    completed_window: float = 604800.0,
) -> tuple[set[int], set[int]]:
    """
    Get pending/in-progress and recently-completed scene_ids in a single SQLite pass.

    Also ensures a composite index on (status, timestamp) exists and periodically
    prunes acked (status=5) rows older than completed_window.

    Args:
        queue_path: Path to queue directory (contains data.db)
        completed_window: How far back (in seconds) to include completed items.
            Defaults to 604800 (7 days). Pass 0 to skip completed rows entirely.

    Returns:
        Tuple of (pending_or_in_progress_ids, recently_completed_ids).
    """
    db_path = os.path.join(queue_path, 'data.db')
    if not os.path.exists(db_path):
        return set(), set()

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ack_queue%'"
        )
        table = cursor.fetchone()
        if not table:
            return set(), set()

        table_name = _safe_table_name(table[0])
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table_name}_status_timestamp "
            f"ON {table_name}(status, timestamp)"
        )

        # Always include pending (0, 1) and in-progress (2) rows.
        # Also include recently-completed (status=5) rows so that a concurrent
        # reconciliation or Sync-All run doesn't re-enqueue items that were just
        # processed — the root cause of the infinite requeue loop.
        now = time.time()
        if completed_window > 0:
            cutoff = now - completed_window
            cursor = conn.execute(
                f"SELECT status, data FROM {table_name} "
                f"WHERE status IN (0, 1, 2) "
                f"OR (status = 5 AND timestamp > ?)",
                (cutoff,),
            )
        else:
            cutoff = None
            cursor = conn.execute(
                f"SELECT status, data FROM {table_name} WHERE status IN (0, 1, 2)"
            )

        pending_ids: set[int] = set()
        completed_ids: set[int] = set()
        for status, raw_data in cursor:
            try:
                job = json.loads(bytes(raw_data).decode('utf-8'))
                sid = job.get('scene_id')
                if sid is not None:
                    if status == 5:
                        completed_ids.add(int(sid))
                    else:
                        pending_ids.add(int(sid))
            except Exception:
                continue

        # Periodically prune acked rows older than completed_window
        if cutoff is not None and (now - _last_prune_times.get(db_path, 0.0) >= _PRUNE_INTERVAL_SECS):
            conn.execute(
                f"DELETE FROM {table_name} WHERE status = 5 AND timestamp <= ?",
                (cutoff,),
            )
            conn.commit()
            _last_prune_times[db_path] = now

        return pending_ids, completed_ids
    finally:
        conn.close()


def get_queued_scene_ids(queue_path: str, completed_window: float = 604800.0) -> set:
    """
    Get scene_ids for all items currently in queue (pending, in-progress, or recently completed).

    Queries SQLite directly and deserializes job data to extract scene_ids.
    Used for deduplication before batch enqueue operations.

    Includes recently-completed items (status=5) to prevent re-enqueue of scenes that
    were just processed in an ongoing batch.  Without this guard, a concurrent
    reconciliation or Sync-All run sees completed rows as "not in queue" and re-enqueues
    them, creating an infinite requeue loop.

    The completed_window uses the queue row's insertion timestamp (set when the job was
    first enqueued, not when it was acked), so it acts as a "was this scene touched in
    a recent batch?" check.  The default 7-day window (604800s) is generous enough to
    cover long-running sync sessions while allowing genuine re-syncs (scenes updated in
    Stash more than a week after their last queue entry) to pass through normally.
    Callers that need a persistent already-synced guard should additionally check
    sync_timestamps from load_sync_timestamps().

    Args:
        queue_path: Path to queue directory (contains data.db)
        completed_window: How far back (in seconds) to include completed items.
            Defaults to 604800 (7 days).  Pass 0 to skip completed rows entirely.

    Returns:
        Set of scene_id integers currently in queue (pending, in-progress, or recently completed)
    """
    pending_ids, completed_ids = get_queued_scene_statuses(
        queue_path, completed_window=completed_window
    )
    return pending_ids | completed_ids


def _get_sync_timestamps_path(data_dir: str) -> str:
    """Path of the old sync timestamps JSON file (imported once, then kept
    as sync_timestamps.json.imported)."""
    return os.path.join(data_dir, 'sync_timestamps.json')


def _get_sync_timestamps_db_path(data_dir: str) -> str:
    """Path of the sync timestamps database."""
    return os.path.join(data_dir, 'sync_timestamps.db')


def _import_sync_timestamps_json(conn: sqlite3.Connection, data_dir: str) -> None:
    """Move timestamps from the old JSON file into the database, once.

    Runs under the file lock the JSON file always used, so two processes
    never import at the same time. The newer of two timestamps for a scene
    wins. The file is then renamed to sync_timestamps.json.imported; one
    that can't be read is renamed to sync_timestamps.json.bad and nothing is
    imported from it. Either way it is never overwritten.
    """
    path = _get_sync_timestamps_path(data_dir)
    if not os.path.exists(path):
        return
    with open(path + '.lock', 'a+') as lock_file:
        lock_exclusive(lock_file, blocking=True)
        try:
            if not os.path.exists(path):
                return  # another process imported it while we waited
            try:
                with open(path, 'r') as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("sync_timestamps.json must contain a JSON object")
                rows = [(int(k), float(v)) for k, v in raw.items()]
            except (json.JSONDecodeError, OSError, ValueError, TypeError) as exc:
                log_warn(
                    f"Could not read {path} ({exc}); keeping it as "
                    f"sync_timestamps.json.bad and starting without it"
                )
                os.replace(path, path + '.bad')
                return
            with conn:
                conn.executemany(
                    'INSERT INTO sync_timestamps (scene_id, synced_at) VALUES (?, ?) '
                    'ON CONFLICT(scene_id) DO UPDATE SET synced_at = MAX(synced_at, excluded.synced_at)',
                    rows,
                )
            os.replace(path, path + '.imported')
            log_info(f"Moved {len(rows)} sync timestamps into sync_timestamps.db")
        finally:
            unlock(lock_file)


def _connect_sync_timestamps(data_dir: str) -> sqlite3.Connection:
    """Open the sync timestamps database, creating it (and importing the old
    JSON file) if needed."""
    os.makedirs(data_dir, exist_ok=True)
    conn = sqlite3.connect(_get_sync_timestamps_db_path(data_dir), timeout=30)
    try:
        conn.execute(
            'CREATE TABLE IF NOT EXISTS sync_timestamps '
            '(scene_id INTEGER PRIMARY KEY, synced_at REAL NOT NULL)'
        )
        _import_sync_timestamps_json(conn, data_dir)
    except Exception:
        conn.close()
        raise
    return conn


def load_sync_timestamps(data_dir: str) -> dict[int, float]:
    """
    Load sync timestamps.

    Args:
        data_dir: Queue data directory (same as queue_path)

    Returns:
        Dict mapping scene_id -> last_synced_at timestamp (empty if they
        can't be read)
    """
    if not os.path.exists(_get_sync_timestamps_db_path(data_dir)) and \
            not os.path.exists(_get_sync_timestamps_path(data_dir)):
        return {}
    try:
        conn = _connect_sync_timestamps(data_dir)
    except (sqlite3.Error, OSError) as e:
        log_warn(f"Could not read sync timestamps: {e}")
        return {}
    try:
        return {int(k): v for k, v in conn.execute('SELECT scene_id, synced_at FROM sync_timestamps')}
    except sqlite3.Error as e:
        log_warn(f"Could not read sync timestamps: {e}")
        return {}
    finally:
        conn.close()


def save_sync_timestamp(data_dir: str, scene_id: int, timestamp: float) -> bool:
    """
    Save sync timestamp for a scene.

    Writes one row of a small SQLite database, so the cost doesn't grow with
    the number of scenes synced (the old JSON file was read and rewritten in
    full after every scene).

    Args:
        data_dir: Queue data directory
        scene_id: Scene ID that was synced
        timestamp: time.time() when sync completed

    Returns:
        True if saved, False if the database couldn't be written.
    """
    try:
        conn = _connect_sync_timestamps(data_dir)
    except (sqlite3.Error, OSError) as e:
        log_warn(f"Could not save sync timestamp for scene {scene_id}: {e}")
        return False
    try:
        with conn:
            conn.execute(
                'INSERT OR REPLACE INTO sync_timestamps (scene_id, synced_at) VALUES (?, ?)',
                (int(scene_id), float(timestamp)),
            )
        return True
    except sqlite3.Error as e:
        log_warn(f"Could not save sync timestamp for scene {scene_id}: {e}")
        return False
    finally:
        conn.close()
