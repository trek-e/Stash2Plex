"""
Reconciliation scheduler for automatic gap detection.

Since Stash plugins are invoked per-event (not long-running), the scheduler
uses a check-on-invocation pattern: each plugin run checks if reconciliation
is due based on persisted state in reconciliation_state.json.
"""

import json
import os
import tempfile
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

from shared.file_lock import lock_exclusive, lock_shared, unlock
from shared.log import create_logger
_, log_debug, log_info, _, _ = create_logger("Scheduler")

# Interval to seconds mapping
INTERVAL_SECONDS = {
    'never': 0,
    'hourly': 3600,
    'daily': 86400,
    'weekly': 604800,
}

# Scope to engine scope mapping
SCOPE_MAP = {
    'all': 'all',
    '24h': 'recent',
    '7days': 'recent_7days',
}


@dataclass
class ReconciliationState:
    """Persisted state for reconciliation scheduling."""
    last_run_time: float = 0.0          # time.time() of last run
    last_run_scope: str = ""            # scope used
    last_gaps_found: int = 0            # total gaps detected
    last_gaps_by_type: dict = field(default_factory=dict)  # {empty: N, stale: N, missing: N}
    last_enqueued: int = 0              # gaps enqueued
    last_scenes_checked: int = 0        # scenes checked
    is_startup_run: bool = False        # was last run a startup trigger?
    run_count: int = 0                  # total runs


class ReconciliationScheduler:
    """Manages auto-reconciliation scheduling via persisted state.

    NOT a timer/thread. On each plugin invocation, call is_due() to check
    if reconciliation should run based on interval config and last run time.
    """

    STATE_FILE = 'reconciliation_state.json'

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.state_path = os.path.join(data_dir, self.STATE_FILE)

    def _read_state_unlocked(self) -> ReconciliationState:
        """Read reconciliation state from disk (caller must hold appropriate lock)."""
        try:
            if os.path.exists(self.state_path):
                with open(self.state_path, 'r') as f:
                    data = json.load(f)
                    return ReconciliationState(**data)
        except (json.JSONDecodeError, TypeError, KeyError, OSError) as e:
            log_debug(f"Failed to load reconciliation state, using defaults: {e}")
        return ReconciliationState()

    def _write_state_unlocked(self, state: ReconciliationState) -> None:
        """Atomically write reconciliation state to disk (caller must hold LOCK_EX)."""
        _atomic_write_json(self.state_path, asdict(state))

    def load_state(self) -> ReconciliationState:
        """Load reconciliation state from disk with file locking.

        Uses platform file locking on state_path + '.lock' to prevent concurrent access races.
        """
        lock_path = self.state_path + '.lock'
        try:
            if not os.path.exists(self.state_path):
                return ReconciliationState()
            with open(lock_path, 'a+') as lock_file:
                lock_shared(lock_file)
                try:
                    return self._read_state_unlocked()
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to load reconciliation state, using defaults: {e}")
        return ReconciliationState()

    def save_state(self, state: ReconciliationState) -> None:
        """Save reconciliation state to disk atomically with file locking.

        Uses exclusive lock during write to prevent concurrent modification.
        Atomic write via tmp file + os.replace() ensures no partial writes.
        """
        lock_path = self.state_path + '.lock'
        try:
            with open(lock_path, 'a+') as lock_file:
                lock_exclusive(lock_file)
                try:
                    self._write_state_unlocked(state)
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to save reconciliation state: {e}")

    def is_due(self, interval: str, now: Optional[float] = None) -> bool:
        """Check if auto-reconciliation is due based on interval and last run time.

        Args:
            interval: 'never', 'hourly', 'daily', 'weekly'
            now: Current time (default: time.time()). For testing.

        Returns:
            True if reconciliation should run now.
        """
        if interval == 'never':
            return False

        interval_secs = INTERVAL_SECONDS.get(interval, 0)
        if interval_secs == 0:
            return False

        if now is None:
            now = time.time()

        state = self.load_state()
        elapsed = now - state.last_run_time
        return elapsed >= interval_secs

    def is_startup_due(self, now: Optional[float] = None) -> bool:
        """Check if startup reconciliation should run.

        Startup reconciliation runs if the plugin has never run reconciliation
        before, or if more than 1 hour has passed since the last run.
        This avoids re-running on rapid Stash restarts.

        Args:
            now: Current time (default: time.time()). For testing.

        Returns:
            True if startup reconciliation should run.
        """
        if now is None:
            now = time.time()

        state = self.load_state()
        if state.last_run_time == 0.0:
            return True  # Never run before

        elapsed = now - state.last_run_time
        return elapsed >= 3600  # At least 1 hour since last run

    def claim_if_due(self, interval: str, is_startup: bool = False,
                     now: Optional[float] = None) -> bool:
        """Atomically claim the reconciliation slot if it is due.

        Acquires LOCK_EX on the state file, re-reads last_run_time, and if the
        run is still due, writes a claim timestamp immediately (before any scan
        starts) so concurrent callers see the updated time and skip.

        This eliminates the TOCTOU race in maybe_auto_reconcile() where N
        concurrent callers all read the old timestamp under LOCK_SH, all
        decide the interval has elapsed, and all launch full scans in parallel.

        Args:
            interval: Interval string (used for ``is_due`` check) OR ignored
                      when ``is_startup=True`` (startup uses the 1-hour rule).
            is_startup: When True, apply the startup-due rule (last_run_time==0
                        or elapsed>=3600) instead of the interval rule.
            now: Current time (default: time.time()). For testing.

        Returns:
            True  — slot claimed; caller must proceed with the scan.
            False — another process already claimed (or interval not elapsed).
        """
        if now is None:
            now = time.time()

        # Fast-path: skip lock if the plain check already says "not due"
        # (avoids lock contention on the common no-op path).
        if is_startup:
            if not self.is_startup_due(now=now):
                return False
        else:
            if not self.is_due(interval, now=now):
                return False

        lock_path = self.state_path + '.lock'
        try:
            with open(lock_path, 'w') as lock_file:
                lock_exclusive(lock_file)
                try:
                    # Re-read under exclusive lock (another process may have
                    # claimed the slot between our fast-path check and here).
                    try:
                        if os.path.exists(self.state_path):
                            with open(self.state_path, 'r') as f:
                                data = json.load(f)
                                state = ReconciliationState(**data)
                        else:
                            state = ReconciliationState()
                    except (json.JSONDecodeError, TypeError, KeyError, OSError):
                        state = ReconciliationState()

                    # Re-check under the exclusive lock
                    if is_startup:
                        if state.last_run_time != 0.0 and (now - state.last_run_time) < 3600:
                            return False  # Another process claimed it
                    else:
                        interval_secs = INTERVAL_SECONDS.get(interval, 0)
                        if interval_secs == 0:
                            return False
                        if (now - state.last_run_time) < interval_secs:
                            return False  # Another process claimed it

                    # Still due — write claim timestamp NOW, before the scan
                    state.last_run_time = now
                    import dataclasses
                    _atomic_write_json(self.state_path, dataclasses.asdict(state))
                    return True
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"claim_if_due: lock/write failed, proceeding conservatively: {e}")
            return False

    def record_run(self, result, scope: str, is_startup: bool = False) -> None:
        """Record a completed reconciliation run atomically under LOCK_EX.

        Args:
            result: GapDetectionResult from engine.run()
            scope: Scope string used
            is_startup: Whether this was a startup-triggered run
        """
        lock_path = self.state_path + '.lock'
        try:
            with open(lock_path, 'a+') as lock_file:
                lock_exclusive(lock_file)
                try:
                    state = self._read_state_unlocked()
                    state.last_run_time = time.time()
                    state.last_run_scope = scope
                    state.last_gaps_found = result.total_gaps
                    state.last_gaps_by_type = {
                        'empty_metadata': result.empty_metadata_count,
                        'stale_sync': result.stale_sync_count,
                        'missing': result.missing_count,
                    }
                    state.last_enqueued = result.enqueued_count
                    state.last_scenes_checked = result.scenes_checked
                    state.is_startup_run = is_startup
                    state.run_count += 1
                    self._write_state_unlocked(state)
                finally:
                    unlock(lock_file)
        except OSError as e:
            log_debug(f"Failed to record reconciliation run: {e}")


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
