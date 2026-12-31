"""
Background worker for processing sync jobs.

Implements reliable job processing with acknowledgment workflow:
- Acknowledges successful jobs
- Retries transient failures with exponential backoff
- Moves permanently failed jobs to DLQ
- Circuit breaker pauses processing during Plex outages
"""

import os
import time
import threading
from typing import Optional, TYPE_CHECKING

from worker.stats import SyncStats

# Lazy imports to avoid circular import with validation module
# These are imported inside _update_metadata() where they're used

from shared.log import create_logger
from shared.http_safety import (
    safe_urlopen, read_limited, DEFAULT_MAX_IMAGE_BYTES, DEFAULT_MAX_JSON_BYTES,
)
log_trace, log_debug, log_info, log_warn, log_error = create_logger("Worker")

# Lazy imports to avoid module-level pollution in tests
# These functions are imported inside methods that use them
# to ensure imports are fresh and not polluted by test mocking

if TYPE_CHECKING:
    from validation.config import Stash2PlexConfig
    from plex.client import PlexClient
    from plex.cache import PlexCache, MatchCache


_CREDENTIAL_QUERY_PARAMS = {'apikey', 'api_key', 'token'}


def resolve_stash_asset_url(asset_url: str, stash_url: Optional[str]) -> str:
    """
    Re-point a Stash-reported asset URL at the base URL the plugin already
    knows is reachable.

    Stash builds asset URLs (e.g. paths.screenshot) from its own configured
    base address, which may be unreachable from the plugin's container (a
    0.0.0.0 bind, an internal-only hostname, etc.) even when the plugin's
    own stash_url is healthy. This swaps the scheme/host/port for the ones
    from stash_url while preserving the asset's path, query and fragment.

    Args:
        asset_url: The URL Stash reported for the asset.
        stash_url: The plugin's own configured/derived Stash base URL.

    Returns:
        The asset URL, re-pointed at stash_url's host when appropriate.
    """
    if not stash_url:
        return asset_url

    from urllib.parse import urlsplit, urlunsplit, urljoin

    parsed_asset = urlsplit(asset_url)
    parsed_stash = urlsplit(stash_url)

    if not parsed_asset.scheme and not parsed_asset.netloc:
        # Relative URL - join it onto the known-good base.
        return urljoin(stash_url, asset_url)

    if parsed_asset.netloc.lower() == parsed_stash.netloc.lower():
        # Already pointed at the same host - nothing to rewrite.
        return asset_url

    return urlunsplit((
        parsed_stash.scheme,
        parsed_stash.netloc,
        parsed_asset.path,
        parsed_asset.query,
        parsed_asset.fragment,
    ))


def redact_url_credentials(url: str) -> str:
    """
    Redact credential-bearing query parameters from a URL before logging.

    Redacts apikey/api_key/token values (case-insensitive keys); leaves
    everything else untouched.
    """
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

    parsed = urlsplit(url)
    if not parsed.query:
        return url

    params = parse_qsl(parsed.query, keep_blank_values=True)
    redacted_any = False
    new_params = []
    for key, value in params:
        if key.lower() in _CREDENTIAL_QUERY_PARAMS:
            new_params.append((key, 'REDACTED'))
            redacted_any = True
        else:
            new_params.append((key, value))

    if not redacted_any:
        return url

    new_query = urlencode(new_params)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def is_stash_scene_preview_url(url: Optional[str]) -> bool:
    """True for Stash's /scene/<id>/preview URL: the scene's preview video.

    Jobs queued before the background fix carry it as background_url.
    """
    import re
    from urllib.parse import urlsplit

    if not url or not isinstance(url, str):
        return False
    return bool(re.search(r'/scene/[^/]+/preview/?$', urlsplit(url).path))


def image_kind(data: bytes) -> Optional[str]:
    """The image format the bytes start with, or None if they aren't an image
    Plex can decode (a video, an HTML error page, ...)."""
    if not data:
        return None
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'BM'):
        return 'bmp'
    if data[:4] in (b'II*\x00', b'MM\x00*'):
        return 'tiff'
    # AVIF and HEIF share MP4's container; the brand after 'ftyp' tells them apart.
    if data[4:8] == b'ftyp':
        brand = data[8:12]
        if brand in (b'avif', b'avis'):
            return 'avif'
        if brand in (b'heic', b'heix', b'hevc', b'hevx', b'heim', b'heis', b'mif1', b'msf1'):
            return 'heif'
    return None


# Formats every part of Plex reads; its UltraBlurProcessor can't decode WebP
# ("Failed to decode image data"), and Stash keeps scraped covers as WebP.
_PLEX_SAFE_IMAGE_KINDS = ('jpeg', 'png')


def pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def to_jpeg(data: bytes) -> Optional[bytes]:
    """Re-encode an image as JPEG, or None if Pillow is missing or can't read it."""
    try:
        from io import BytesIO
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(data)) as img:
            img.seek(0)
            if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                rgba = img.convert('RGBA')
                flat = Image.new('RGB', rgba.size, (0, 0, 0))
                flat.paste(rgba, mask=rgba.split()[-1])
                img = flat
            elif img.mode != 'RGB':
                img = img.convert('RGB')
            out = BytesIO()
            img.save(out, format='JPEG', quality=92)
            return out.getvalue()
    except Exception:
        return None


def _describe_non_image(data: bytes) -> str:
    if data[4:8] == b'ftyp':
        return 'an MP4 video'
    if data[:4] == b'\x1aE\xdf\xa3':
        return 'a WebM/Matroska video'
    head = data[:64].lstrip().lower()
    if head.startswith((b'<!doctype', b'<html')):
        return 'an HTML page'
    return 'not a known image format'


class TransientError(Exception):
    """Retry-able errors (network, timeout, 5xx)"""
    pass


class PermanentError(Exception):
    """Non-retry-able errors (4xx except 429, validation)"""
    pass


class SyncWorker:
    """
    Background worker that processes sync jobs from the queue.

    Runs in a daemon thread and processes jobs with proper acknowledgment:
    - Success: ack_job
    - Transient failure: exponential backoff retry with metadata in job
    - Permanent failure or max retries: fail_job + DLQ
    - Circuit breaker: pauses processing after consecutive failures
    """

    def __init__(
        self,
        queue_manager: 'QueueManager',
        dlq: 'DeadLetterQueue',
        config: 'Stash2PlexConfig',
        data_dir: Optional[str] = None,
        max_retries: int = 5,
    ):
        """
        Initialize sync worker.

        Args:
            queue_manager: QueueManager instance (owns queue + dedup)
            dlq: DeadLetterQueue for permanently failed jobs
            config: Stash2PlexConfig with Plex URL, token, and timeouts
            data_dir: Plugin data directory for sync timestamp updates
            max_retries: Maximum retry attempts before moving to DLQ (default for standard errors)
        """
        self.queue_manager = queue_manager
        self.dlq = dlq
        self.config = config
        self.data_dir = data_dir
        self.max_retries = max_retries
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self._plex_client: Optional['PlexClient'] = None

        # Initialize caches (lazy, created on first use)
        self._library_cache: Optional['PlexCache'] = None
        self._match_cache: Optional['MatchCache'] = None

        # Studio/network collection naming and artwork (lazy, see _get_studio_collections)
        self._studio_collections = None

        # Initialize stats tracking
        self._stats = SyncStats()
        if data_dir is not None:
            stats_path = os.path.join(data_dir, 'stats.json')
            self._stats = SyncStats.load_from_file(stats_path)

        # DLQ status logging interval
        self._jobs_since_dlq_log = 0
        self._dlq_log_interval = 10  # Log DLQ status every 10 jobs

        # Outage history tracking
        if data_dir is not None:
            from worker.outage_history import OutageHistory
            self._outage_history = OutageHistory(data_dir)
        else:
            self._outage_history = None

        # Circuit breaker for resilience during Plex outages
        from worker.circuit_breaker import CircuitBreaker

        # Enable state persistence when data_dir is available
        cb_state_file = None
        if data_dir is not None:
            cb_state_file = os.path.join(data_dir, 'circuit_breaker.json')

        self.circuit_breaker = CircuitBreaker(
            failure_threshold=5,
            recovery_timeout=60.0,
            success_threshold=1,
            state_file=cb_state_file,
            outage_history=self._outage_history
        )

        # Worker exclusion lock file descriptor (set by try_start_exclusive)
        self._lock_fd = None

        # Health check state for active probes during OPEN circuit
        self._last_health_check: float = 0.0
        self._health_check_interval: float = 5.0  # Initial: 5s
        self._consecutive_health_failures: int = 0

        # Recovery rate limiter for graduated queue drain
        from worker.rate_limiter import RecoveryRateLimiter
        self._rate_limiter = RecoveryRateLimiter()
        self._was_in_recovery = False

        # Check if recovery period is active from prior session (cross-restart continuity)
        if data_dir is not None:
            from worker.recovery import RecoveryScheduler
            recovery_scheduler = RecoveryScheduler(data_dir, outage_history=self._outage_history)
            recovery_state = recovery_scheduler.load_state()
            if recovery_state.recovery_started_at > 0:
                # Recovery period was active before restart — resume from current position
                self._rate_limiter.start_recovery_period(now=recovery_state.recovery_started_at)
                self._was_in_recovery = True
                log_info("Resuming recovery rate limiting from prior session")

    def start(self):
        """Start the background worker thread"""
        if self.running:
            log_trace("Already running")
            return

        # Cleanup old DLQ entries
        retention_days = getattr(self.config, 'dlq_retention_days', 30)
        self.dlq.delete_older_than(days=retention_days)

        # Log DLQ status on startup
        self._log_dlq_status()

        self.running = True
        self.thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.thread.start()
        log_info("Started")

    def try_acquire_drain_lock(self, resume_orphaned: bool = True) -> bool:
        """
        Acquire the worker exclusion lock WITHOUT starting a background thread.

        This is the shared ownership primitive used by both:
        - ``try_start_exclusive()`` — acquires lock then starts the daemon thread.
        - ``handle_process_queue()`` — acquires lock then calls ``run_batch()``
          directly (foreground synchronous drain).

        Only one process may hold the drain lock at a time regardless of whether
        it is running in background-thread or foreground-batch mode.

        Args:
            resume_orphaned: If True, resume in-progress items left by a prior
                             crashed process. Pass False for hook invocations.

        Returns:
            True  — lock acquired; caller must call ``_release_lock()`` when done.
            False — lock held by another process; caller should exit.
        """
        if self.data_dir is None:
            # No data_dir: can't create lock file, proceed unconditionally
            return True

        lock_path = os.path.join(self.data_dir, 'worker.lock')
        try:
            from shared.file_lock import lock_exclusive
            self._lock_fd = open(lock_path, 'w')
            if not lock_exclusive(self._lock_fd, blocking=False):
                self._lock_fd.close()
                self._lock_fd = None
                return False
        except (BlockingIOError, OSError):
            # Lock held by another process
            if self._lock_fd:
                self._lock_fd.close()
                self._lock_fd = None
            return False

        try:
            if resume_orphaned:
                from sync_queue.operations import resume_orphaned_items
                resumed = resume_orphaned_items(self.queue_manager.queue_path)
                if resumed == 0:
                    log_trace("No orphaned items to resume")
            else:
                log_trace("Skipping orphaned item resume (hook invocation)")
        except Exception as e:
            log_error(f"Failed during orphan resume: {e}")
            self._release_lock()
            return False

        return True

    def try_start_exclusive(self, resume_orphaned: bool = True) -> bool:
        """
        Acquire the worker exclusion lock and start the background thread.

        Only one plugin process should drain the queue at a time. During bulk
        scans many hook processes fire concurrently; without this lock each
        starts its own worker thread, causing cascading Plex API timeouts.

        Delegates lock acquisition to ``try_acquire_drain_lock()`` then starts
        the background worker thread. Use ``try_acquire_drain_lock()`` directly
        when you need the lock for a foreground ``run_batch()`` call instead.

        Args:
            resume_orphaned: If True, resume in-progress items left by a prior
                             crashed process before starting. Pass False for hook
                             invocations — an orphaned PlexNotFound item stuck in
                             library.all() would monopolise the 10-second hook
                             window and block all newer jobs.

        Returns:
            True  — lock acquired, worker started.
            False — lock held by another process; caller should enqueue only.
        """
        if not self.try_acquire_drain_lock(resume_orphaned=resume_orphaned):
            return False

        try:
            self.start()
        except Exception as e:
            log_error(f"Failed to start worker: {e}")
            self._release_lock()
            return False

        return True

    def _release_lock(self):
        """Release the worker exclusion lock if held."""
        if self._lock_fd is None:
            return
        try:
            from shared.file_lock import unlock
            unlock(self._lock_fd)
        except OSError:
            pass
        try:
            self._lock_fd.close()
        except OSError:
            pass
        self._lock_fd = None

    def _log_dlq_status(self):
        """Log DLQ status if jobs present."""
        count = self.dlq.get_count()
        if count > 0:
            log_warn(f"DLQ contains {count} failed jobs requiring review")
            recent = self.dlq.get_recent(limit=5)
            for entry in recent:
                log_debug(
                    f"DLQ #{entry['id']}: scene {entry['scene_id']} - "
                    f"{entry['error_type']}: {entry['error_message'][:80]}"
                )

    def _log_batch_summary(self):
        """Log periodic summary of sync operations with JSON stats."""
        import json

        stats = self._stats

        # Human-readable summary line
        log_info(
            f"Sync summary: {stats.jobs_succeeded}/{stats.jobs_processed} succeeded "
            f"({stats.success_rate:.1f}%), avg {stats.avg_processing_time*1000:.0f}ms, "
            f"confidence: {stats.high_confidence_matches} high / {stats.low_confidence_matches} low"
        )

        # JSON batch summary for machine parsing
        stats_dict = {
            "processed": stats.jobs_processed,
            "succeeded": stats.jobs_succeeded,
            "failed": stats.jobs_failed,
            "to_dlq": stats.jobs_to_dlq,
            "success_rate": f"{stats.success_rate:.1f}%",
            "avg_time_ms": int(stats.avg_processing_time * 1000),
            "high_confidence": stats.high_confidence_matches,
            "low_confidence": stats.low_confidence_matches,
            "errors_by_type": stats.errors_by_type,
        }
        log_info(f"Stats: {json.dumps(stats_dict)}")

        # DLQ summary if items present (using get_error_summary method)
        dlq_summary = self.dlq.get_error_summary()
        if dlq_summary:
            total = sum(dlq_summary.values())
            breakdown = ", ".join(f"{count} {err_type}" for err_type, count in dlq_summary.items())
            log_warn(f"DLQ contains {total} items: {breakdown}")

    def close(self) -> None:
        """Close caches and Plex client session to release resources."""
        if self._studio_collections is not None:
            try:
                self._studio_collections.flush()
            except Exception as e:
                log_debug(f"Error saving collection records: {e}")

        if self._library_cache is not None:
            try:
                self._library_cache.close()
            except Exception as e:
                log_debug(f"Error closing library cache: {e}")
            finally:
                self._library_cache = None

        if self._match_cache is not None:
            try:
                self._match_cache.close()
            except Exception as e:
                log_debug(f"Error closing match cache: {e}")
            finally:
                self._match_cache = None

        if self._plex_client is not None:
            try:
                self._plex_client.close()
            except Exception as e:
                log_debug(f"Error closing Plex client: {e}")
            finally:
                self._plex_client = None

    def stop(self):
        """Stop the background worker thread and release the exclusion lock."""
        if not self.running:
            self.close()
            self._release_lock()
            return

        log_trace("Stopping worker...")
        self.running = False

        if self.thread:
            # Give current job time to finish (get timeout=2s + processing)
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                log_warn("Worker thread did not stop within 10s — current job may be reprocessed")

        self.close()
        self._release_lock()
        log_trace("Worker stopped")

    def _prepare_for_retry(self, job: dict, error: Exception) -> dict:
        """
        Add retry metadata to job before re-enqueueing.

        Stores retry_count, next_retry_at, and last_error_type in job dict
        so retry state survives worker restart (crash-safe).

        Args:
            job: Job dict to update
            error: The exception that caused the retry

        Returns:
            Updated job dict with retry metadata
        """
        from worker.backoff import calculate_delay, get_retry_params

        current_retry_count = job.get('retry_count', 0)
        base, cap, max_retries = get_retry_params(error, current_retry_count)
        retry_count = current_retry_count + 1
        delay = calculate_delay(retry_count - 1, base, cap)  # -1 because we just incremented

        job['retry_count'] = retry_count
        job['next_retry_at'] = time.time() + delay
        job['last_error_type'] = type(error).__name__
        return job

    def _is_ready_for_retry(self, job: dict) -> bool:
        """
        Check if job's backoff delay has elapsed.

        Args:
            job: Job dict with optional next_retry_at field

        Returns:
            True if job is ready for processing (no delay or delay elapsed)
        """
        next_retry_at = job.get('next_retry_at', 0)
        return time.time() >= next_retry_at

    def _get_max_retries_for_error(self, error: Exception) -> int:
        """
        Get max retries based on error type.

        PlexNotFound errors get more retries (12) to allow for library scanning.
        Other transient errors use the standard max_retries (5).

        Args:
            error: The exception that triggered the retry

        Returns:
            Maximum number of retries for this error type
        """
        from worker.backoff import get_retry_params
        _, _, max_retries = get_retry_params(error)
        return max_retries

    def _requeue_with_metadata(self, job: dict):
        """
        Re-enqueue job with updated retry metadata.

        persist-queue's nack() doesn't support modifying job data,
        so we ack the current job and enqueue a fresh copy with
        updated metadata. Bypasses dedup — the scene is still in flight.

        Args:
            job: Job dict with retry metadata already added
        """
        from sync_queue.operations import _job_counter

        scene_id = job.get('scene_id')
        new_job = {
            'job_id': next(_job_counter),
            'scene_id': scene_id,
            'update_type': job.get('update_type'),
            'data': job.get('data', {}),
            'enqueued_at': job.get('enqueued_at', time.time()),
            'job_key': job.get('job_key', f"scene_{scene_id}"),
            'retry_count': job.get('retry_count', 0),
            'next_retry_at': job.get('next_retry_at', 0),
            'last_error_type': job.get('last_error_type'),
        }
        self.queue_manager.reenqueue(job, new_job)

    def _trigger_scan_on_not_found(self, item: dict) -> None:
        """
        Best-effort: ask Plex to scan the library section for this scene's
        path the moment we learn Plex is missing it.

        This is the fix for #12/D1 — trigger_plex_scan_for_scene previously
        had no callers. We already resolved the scene's file path during
        _process_job, so we pass it straight through instead of making a
        second Stash round-trip.

        Never raises into the retry/DLQ pipeline: any failure here just
        means we fall back to Plex's own scheduled scan, exactly as before
        this fix existed.
        """
        try:
            if not self.config or not getattr(self.config, 'trigger_plex_scan', False):
                return
            data = item.get('data') or {}
            file_path = data.get('path')
            scene_id = item.get('scene_id')
            if not file_path or scene_id is None:
                return

            from Stash2Plex import trigger_plex_scan_for_scene

            trigger_plex_scan_for_scene(
                int(scene_id),
                stash=None,
                file_path=file_path,
                data_dir=self.data_dir,
                cfg=self.config,
            )
        except Exception as e:
            log_debug(f"Plex scan trigger on PlexNotFound failed (non-fatal): {e}")

    def _handle_job(self, item: dict, recently_synced: set, sync_timestamps: dict) -> str:
        """
        Process one dequeued job through the full ack/retry/DLQ pipeline.

        Handles in-session and cross-session dedup, all error branches, and
        updates recently_synced on success. Both _worker_loop and run_batch
        call this so retry/DLQ logic lives in exactly one place.

        Args:
            item: Dequeued job dict (already passed backoff check by caller)
            recently_synced: Mutable set of scene_ids synced this session/batch
            sync_timestamps: Cross-session sync timestamps for stale-entry dedup

        Returns:
            'success'    — job processed, caller should apply inter-job delay
            'skipped'    — dedup hit, acked without processing
            'retrying'   — requeued with backoff
            'failed'     — moved to DLQ
            'server_down' — Plex unreachable, nacked; caller should break/pause
        """
        from worker.circuit_breaker import CircuitState
        from plex.exceptions import PlexServerDown, PlexNotFound

        scene_id = item.get('scene_id')
        jid = item.get('job_id') or scene_id
        retry_count = item.get('retry_count', 0)

        # In-session dedup: skip scenes already synced this run
        if scene_id is not None and scene_id in recently_synced:
            self.queue_manager.ack(item)
            log_debug(f"Job {jid} skipped — scene {scene_id} already synced this session")
            return 'skipped'

        # Cross-session dedup: skip stale queue entries from before the last sync
        if scene_id is not None and sync_timestamps:
            enqueued_at = item.get('enqueued_at', 0)
            last_synced = sync_timestamps.get(int(scene_id))
            if last_synced and enqueued_at <= last_synced and retry_count == 0:
                self.queue_manager.ack(item)
                log_debug(f"Job {jid} skipped — scene {scene_id} already synced "
                          f"(enqueued {enqueued_at:.0f} <= synced {last_synced:.0f})")
                return 'skipped'

        log_debug(f"Processing job {jid} for scene {scene_id} (attempt {retry_count + 1})")
        _job_start = time.perf_counter()

        try:
            confidence = self._process_job(item)
            _job_elapsed = time.perf_counter() - _job_start
            self._stats.record_success(_job_elapsed, confidence=confidence or 'high')

            previous_state = self.circuit_breaker.state
            self.queue_manager.ack(item)
            self.circuit_breaker.record_success()
            self._rate_limiter.record_result(success=True)

            # Detect HALF_OPEN -> CLOSED transition and start graduated recovery drain
            if previous_state == CircuitState.HALF_OPEN and self.circuit_breaker.state == CircuitState.CLOSED:
                self._rate_limiter.start_recovery_period()
                self._was_in_recovery = True
                if self.data_dir is not None:
                    from worker.recovery import RecoveryScheduler
                    scheduler = RecoveryScheduler(self.data_dir, outage_history=self._outage_history)
                    state = scheduler.load_state()
                    state.recovery_started_at = time.time()
                    scheduler.save_state(state)
                log_info("Recovery period started: graduated rate limiting enabled")

            log_info(f"Job {jid} completed")
            if scene_id is not None:
                recently_synced.add(scene_id)

            # Periodic stats/cache summary
            self._jobs_since_dlq_log += 1
            if self._jobs_since_dlq_log >= self._dlq_log_interval:
                self._log_batch_summary()
                self._log_cache_stats()
                self._jobs_since_dlq_log = 0
                if self.data_dir is not None:
                    stats_path = os.path.join(self.data_dir, 'stats.json')
                    self._stats.save_to_file(stats_path)

            return 'success'

        except PlexServerDown:
            self.queue_manager.nack(item)
            self.circuit_breaker.record_failure()
            self._rate_limiter.record_result(success=False)
            if self.circuit_breaker.state == CircuitState.OPEN:
                pending = self.queue_manager.get_queue().size
                log_warn(f"Plex server is down — pausing, {pending} job(s) waiting")
            return 'server_down'

        except PlexNotFound as e:
            _job_elapsed = time.perf_counter() - _job_start
            skip_not_found = bool(self.config and getattr(self.config, 'skip_not_found', False))
            # Fire the scan on the FIRST PlexNotFound for this job (not on every
            # retry), and never when skip_not_found is enabled — that setting
            # means the user has deliberately declared a partial Plex library.
            if not skip_not_found and retry_count == 0:
                self._trigger_scan_on_not_found(item)
            if skip_not_found:
                self.queue_manager.ack(item)
                log_info(f"Job {jid} skipped — scene {scene_id} not in Plex (skip_not_found enabled)")
                self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=False)
                return 'skipped'
            job = self._prepare_for_retry(item, e)
            max_retries = self._get_max_retries_for_error(e)
            job_retry_count = job.get('retry_count', 0)
            if job_retry_count >= max_retries:
                log_warn(f"Job {jid} exceeded max retries ({max_retries}), moving to DLQ")
                self.queue_manager.fail(item)
                self.dlq.add(job, e, job_retry_count)
                self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=True)
                return 'failed'
            delay = job.get('next_retry_at', 0) - time.time()
            log_debug(f"Job {jid} not in Plex yet (attempt {job_retry_count}/{max_retries}), retry in {delay:.1f}s")
            self._requeue_with_metadata(job)
            self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=False)
            return 'retrying'

        except TransientError as e:
            _job_elapsed = time.perf_counter() - _job_start
            self.circuit_breaker.record_failure()
            self._rate_limiter.record_result(success=False)
            if self.circuit_breaker.state == CircuitState.OPEN:
                log_warn(f"Circuit breaker OPENED after {type(e).__name__}: {e}")
            job = self._prepare_for_retry(item, e)
            max_retries = self._get_max_retries_for_error(e)
            job_retry_count = job.get('retry_count', 0)
            if job_retry_count >= max_retries:
                log_warn(f"Job {jid} exceeded max retries ({max_retries}), moving to DLQ")
                self.queue_manager.fail(item)
                self.dlq.add(job, e, job_retry_count)
                self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=True)
                return 'failed'
            delay = job.get('next_retry_at', 0) - time.time()
            log_debug(f"Job {jid} failed (attempt {job_retry_count}/{max_retries}), retry in {delay:.1f}s: {e}")
            self._requeue_with_metadata(job)
            self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=False)
            return 'retrying'

        except PermanentError as e:
            _job_elapsed = time.perf_counter() - _job_start
            log_error(f"Job {jid} permanent failure, moving to DLQ: {e}")
            self.queue_manager.fail(item)
            self.dlq.add(item, e, item.get('retry_count', 0))
            self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=True)
            return 'failed'

        except Exception as e:
            _job_elapsed = time.perf_counter() - _job_start
            self.circuit_breaker.record_failure()
            self._rate_limiter.record_result(success=False)
            job = self._prepare_for_retry(item, e)
            max_retries = self.max_retries
            job_retry_count = job.get('retry_count', 0)
            if job_retry_count >= max_retries:
                log_warn(f"Job {jid} unexpected error exceeded max retries ({max_retries}), moving to DLQ: {e}")
                self.queue_manager.fail(item)
                self.dlq.add(job, e, job_retry_count)
                self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=True)
                return 'failed'
            delay = job.get('next_retry_at', 0) - time.time()
            log_warn(f"Job {jid} unexpected error (attempt {job_retry_count}/{max_retries}), retry in {delay:.1f}s: {e}")
            self._requeue_with_metadata(job)
            self._stats.record_failure(type(e).__name__, _job_elapsed, to_dlq=False)
            return 'retrying'

    def _worker_loop(self):
        """Main worker loop - runs in background thread"""

        _recently_synced: set = set()

        # Load sync timestamps for cross-session dedup.
        # If a scene was already synced (timestamp exists and no newer update),
        # skip it — prevents the same scene from being reprocessed every plugin
        # invocation due to auto_resume or stale queue entries.
        _sync_timestamps: dict = {}
        if self.data_dir is not None:
            from sync_queue.operations import load_sync_timestamps as _load_ts
            _sync_timestamps = _load_ts(self.data_dir)

        # Track consecutive not-ready nacks to detect when ALL items are waiting
        # for backoff. Without this, the worker spins dequeuing and nacking
        # thousands of not-ready items per second (the "queue balloon" bug).
        _consecutive_not_ready = 0
        _earliest_retry_at = float('inf')

        while self.running:
            try:
                _dbg = getattr(self.config, 'debug_logging', False)

                # Check circuit breaker first - pause if Plex is down
                if not self.circuit_breaker.can_execute():
                    if _dbg:
                        log_info(f"[DEBUG] Circuit breaker state={self.circuit_breaker.state.value}, sleeping {self.config.poll_interval}s")

                    # Active health check during OPEN state to detect recovery
                    now = time.time()
                    if now - self._last_health_check >= self._health_check_interval:
                        from plex.health import check_plex_health

                        client = self._get_plex_client()
                        is_healthy, latency_ms = check_plex_health(client, timeout=5.0)
                        self._last_health_check = now

                        if is_healthy:
                            # Plex is back online
                            log_info(f"Plex health check passed ({latency_ms:.0f}ms), recovery possible")
                            self._consecutive_health_failures = 0
                            self._health_check_interval = 5.0
                            # NOTE: Do NOT directly modify circuit breaker state here.
                            # Circuit breaker's own recovery_timeout handles OPEN->HALF_OPEN transition.
                            # This health check is informational - the next can_execute() call will
                            # naturally transition to HALF_OPEN if timeout has elapsed.
                        else:
                            # Plex still down, apply backoff
                            self._consecutive_health_failures += 1
                            from worker.backoff import calculate_delay
                            self._health_check_interval = calculate_delay(
                                retry_count=self._consecutive_health_failures,
                                base=5.0,
                                cap=60.0,
                                jitter_seed=None  # Random jitter in production
                            )
                            log_debug(f"Plex health check failed (attempt #{self._consecutive_health_failures}), next check in {self._health_check_interval:.1f}s")

                    # Sleep in small increments so stop() can interrupt quickly
                    for _ in range(int(self.config.poll_interval * 2)):
                        if not self.running:
                            return
                        time.sleep(0.5)
                    continue

                # Rate limit during recovery period (graduated queue drain)
                wait_time = self._rate_limiter.should_wait()
                if wait_time > 0:
                    if _dbg:
                        log_info(f"[DEBUG] Recovery rate limit: waiting {wait_time:.2f}s (rate={self._rate_limiter.current_rate():.1f}/s)")
                    # Sleep in small chunks so stop() can interrupt quickly
                    remaining = wait_time
                    while remaining > 0 and self.running:
                        chunk = min(remaining, 0.5)
                        time.sleep(chunk)
                        remaining -= chunk
                    continue

                # Check if recovery period ended (ramp complete)
                if not self._rate_limiter.is_in_recovery_period() and self._was_in_recovery:
                    self._was_in_recovery = False
                    if self.data_dir is not None:
                        from worker.recovery import RecoveryScheduler
                        scheduler = RecoveryScheduler(self.data_dir, outage_history=self._outage_history)
                        scheduler.clear_recovery_period()
                    log_info("Recovery period complete: normal processing speed resumed")

                # Get next pending job (2 second timeout — short so stop() isn't blocked)
                item = self.queue_manager.get_pending(timeout=2)
                if item is None:
                    if _dbg:
                        log_info("[DEBUG] Queue poll: timeout, no items")
                    continue

                # Check if backoff delay has elapsed
                if not self._is_ready_for_retry(item):
                    next_retry = item.get('next_retry_at', 0)
                    _earliest_retry_at = min(_earliest_retry_at, next_retry)
                    _consecutive_not_ready += 1

                    if _dbg:
                        remaining = next_retry - time.time()
                        _dbg_id = item.get('job_id') or item.get('scene_id')
                        log_info(f"[DEBUG] Job {_dbg_id} backoff not elapsed ({remaining:.1f}s remaining), streak={_consecutive_not_ready}")

                    self.queue_manager.nack(item)

                    # If we've cycled through many not-ready items without finding
                    # a ready one, all items are waiting for backoff. Sleep until
                    # the earliest retry time instead of spinning.
                    # Threshold: after 50 consecutive not-ready nacks (or queue.size,
                    # whichever is larger), assume everything is waiting.
                    queue_size = max(self.queue_manager.get_queue().size, 50)
                    if _consecutive_not_ready >= queue_size:
                        sleep_until = _earliest_retry_at - time.time()
                        # Clamp to [1, 30] seconds — don't sleep too long (stop() responsiveness)
                        # and don't sleep too short (avoid hot loop)
                        sleep_secs = max(1.0, min(30.0, sleep_until))
                        if _dbg:
                            log_info(f"[DEBUG] All {_consecutive_not_ready} items waiting for backoff, sleeping {sleep_secs:.1f}s")
                        else:
                            log_debug(f"All {_consecutive_not_ready} items waiting for backoff, sleeping {sleep_secs:.1f}s")
                        # Sleep in small chunks so stop() can interrupt
                        remaining_sleep = sleep_secs
                        while remaining_sleep > 0 and self.running:
                            chunk = min(remaining_sleep, 0.5)
                            time.sleep(chunk)
                            remaining_sleep -= chunk
                        # Reset counters for next cycle
                        _consecutive_not_ready = 0
                        _earliest_retry_at = float('inf')
                    else:
                        time.sleep(0.1)  # Small delay between individual nacks
                    continue

                # Item is ready — reset not-ready streak
                _consecutive_not_ready = 0
                _earliest_retry_at = float('inf')

                outcome = self._handle_job(item, _recently_synced, _sync_timestamps)
                if outcome == 'success':
                    delay = self.job_delay_secs()
                    if delay > 0:
                        time.sleep(delay)  # job_delay_ms: pause between scenes

            except Exception as e:
                # Worker loop error: log and continue
                log_error(f"Worker loop error: {e}")
                time.sleep(1)  # Avoid tight loop on persistent errors

    def job_delay_secs(self) -> float:
        """The pause after each synced scene, from the job_delay_ms setting."""
        value = getattr(self.config, 'job_delay_ms', 150)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            value = 150
        return min(max(float(value), 0.0), 5000.0) / 1000.0

    def run_batch(
        self,
        progress_callback=None,
        job_delay_secs: float = 0.15,
    ) -> dict:
        """
        Process all pending jobs synchronously, returning when the queue is empty.

        Shares all job-handling logic with the background worker loop via
        _handle_job — retry routing, DLQ, dedup, and cross-session timestamp
        checks are identical in both paths.

        Args:
            progress_callback: Optional callable(float) receiving progress 0-100.
                               Called after every 5 jobs or every 10 seconds.
            job_delay_secs: Inter-job pause in seconds (default 0.15). Keeps
                            Plex from being overwhelmed during large batches.

        Returns:
            Dict with keys 'processed', 'failed', 'skipped'.
        """
        from sync_queue.operations import get_stats

        recently_synced: set = set()
        sync_timestamps: dict = {}
        if self.data_dir is not None:
            from sync_queue.operations import load_sync_timestamps as _load_ts
            sync_timestamps = _load_ts(self.data_dir)

        queue_path = os.path.join(self.data_dir, 'queue') if self.data_dir else None
        total = 0
        if queue_path:
            stats = get_stats(queue_path)
            total = stats['pending'] + stats['in_progress']

        if total == 0:
            dlq_count = 0
            try:
                dlq_count = self.dlq.get_count()
            except Exception as e:
                log_debug(f"Could not check DLQ count for empty-queue message: {e}")
            if dlq_count > 0:
                log_info(
                    f"Queue is empty — nothing to process ({dlq_count} entries in the "
                    f"dead letter queue; run 'View Queue Status' for details)"
                )
            else:
                log_info("Queue is empty — nothing to process")
            if progress_callback:
                progress_callback(100)
            return {'processed': 0, 'failed': 0, 'skipped': 0}

        log_info(f"Starting batch processing of {total} items...")
        if progress_callback:
            progress_callback(0)

        processed = 0
        failed = 0
        skipped = 0
        start_time = time.time()
        last_progress_time = start_time

        # A batch drain should process what is ready and then finish — it must
        # not sit spinning on a job whose retry is scheduled far in the future
        # (the background worker loop is what waits out long backoffs).
        #
        # A not-ready job is left held (unack) instead of nacked or reenqueued:
        # persist-queue's get() only ever returns rows with status < 2 (ready),
        # so an unacked row is skipped by every subsequent get_pending() call
        # this run — the next call naturally returns a different row, letting
        # ready jobs behind it get a turn, with zero new queue rows written.
        # Held jobs are nacked back to ready in the `finally` below so they're
        # never lost, however the loop exits (including exceptions/crashes —
        # and if the process dies before that finally runs, the next drain's
        # try_acquire_drain_lock(resume_orphaned=True) resets orphaned unack
        # rows back to ready as a second-layer safety net).
        deferred_items: list = []
        deferred_count = 0
        earliest_deferred_retry = float('inf')
        MAX_DEFERRED = 500

        try:
            while True:
                if not self.circuit_breaker.can_execute():
                    log_warn("Circuit breaker OPEN — Plex may be unavailable")
                    log_info(f"Processed {processed} items before circuit break")
                    break

                item = self.queue_manager.get_pending(timeout=1)
                if item is None:
                    break  # Nothing left ready (held items are requeued below)

                if not self._is_ready_for_retry(item):
                    next_retry = item.get('next_retry_at', 0)
                    jid = item.get('job_id') or item.get('scene_id')

                    deferred_items.append(item)
                    deferred_count += 1
                    earliest_deferred_retry = min(earliest_deferred_retry, next_retry)
                    delay = next_retry - time.time()
                    log_trace(f"Job {jid} not ready for retry ({delay:.1f}s remaining), deferring to background worker")

                    if len(deferred_items) >= MAX_DEFERRED:
                        log_warn(f"Batch drain hit the {MAX_DEFERRED}-item deferred cap; stopping early")
                        break
                    continue

                outcome = self._handle_job(item, recently_synced, sync_timestamps)

                if outcome == 'success':
                    processed += 1
                    if job_delay_secs > 0:
                        time.sleep(job_delay_secs)
                elif outcome == 'skipped':
                    skipped += 1
                elif outcome == 'failed':
                    failed += 1
                elif outcome == 'server_down':
                    log_info(f"Processed {processed} items before Plex went down")
                    break
                # 'retrying' — job requeued with backoff, continue loop

                now = time.time()
                if progress_callback and (
                    processed % 5 == 0 or (now - last_progress_time) >= 10
                ):
                    progress = min((processed / total) * 100, 100) if total > 0 else 100
                    progress_callback(progress)
                    remaining = self.queue_manager.get_queue().size
                    elapsed = now - start_time
                    rate = processed / elapsed if elapsed > 0 else 0
                    log_info(
                        f"Progress: {processed}/{total} ({progress:.0f}%), "
                        f"{remaining} remaining, {rate:.1f} items/sec"
                    )
                    last_progress_time = now
        finally:
            # Always release held (unack) items back to ready, regardless of
            # how the loop exited, so a not-ready job is never stranded.
            for held in deferred_items:
                self.queue_manager.nack(held)
            self.close()

        elapsed = time.time() - start_time
        if progress_callback:
            progress_callback(100)

        summary = f"Batch processing complete: {processed} succeeded, {failed} failed"
        if skipped > 0:
            summary += f", {skipped} duplicates skipped"
        summary += f" in {elapsed:.1f}s"
        log_info(summary)

        if deferred_count > 0:
            remaining = max(0.0, earliest_deferred_retry - time.time())
            mins, secs = divmod(int(remaining), 60)
            log_info(
                f"Queue drained: {processed} processed, {deferred_count} deferred "
                f"(earliest retry in {mins}m {secs}s)"
            )

        if failed > 0:
            dlq_count = self.dlq.get_count()
            log_warn(f"DLQ contains {dlq_count} items requiring review")

        return {'processed': processed, 'failed': failed, 'skipped': skipped}

    def _fetch_stash_image(self, url: str) -> Optional[bytes]:
        """
        Fetch image from Stash URL.

        Downloads the image bytes so we can upload directly to Plex,
        avoiding issues with Plex not being able to reach Stash's internal URL.

        Args:
            url: Stash image URL (screenshot, preview, etc.)

        Returns:
            Image bytes or None if fetch failed
        """
        import urllib.request
        import urllib.error

        # Stash's own paths.screenshot URL may be unreachable from the
        # plugin's container even when the plugin's own Stash connection is
        # healthy (0.0.0.0 bind, internal-only hostname, etc.) - re-point it
        # at the base URL we know works.
        stash_url = getattr(self.config, 'stash_url', None)
        resolved_url = resolve_stash_asset_url(url, stash_url)
        if resolved_url != url:
            log_debug(
                f"Rewrote Stash asset URL from {redact_url_credentials(url)} "
                f"to {redact_url_credentials(resolved_url)}"
            )
        safe_url = redact_url_credentials(resolved_url)

        try:
            # Build request with authentication from Stash connection
            req = urllib.request.Request(resolved_url)

            # Add API key header if available
            api_key = getattr(self.config, 'stash_api_key', None)
            if api_key:
                req.add_header('ApiKey', api_key)

            # Add session cookie if available
            session_cookie = getattr(self.config, 'stash_session_cookie', None)
            if session_cookie:
                req.add_header('Cookie', session_cookie)

            with safe_urlopen(req, timeout=30) as response:
                return read_limited(response, DEFAULT_MAX_IMAGE_BYTES)
        except urllib.error.URLError as e:
            status = getattr(e, 'code', None)
            status_part = f", status={status}" if status else ""
            log_warn(f" Failed to fetch image from Stash: {e} (url={safe_url}{status_part})")
            return None
        except Exception as e:
            log_warn(f" Image fetch error: {e} (url={safe_url})")
            return None

    def _get_plex_client(self) -> 'PlexClient':
        """
        Get PlexClient with lazy initialization.

        Creates PlexClient on first use to avoid connecting to Plex
        until we actually need to process a job.

        Returns:
            PlexClient instance configured with URL, token, and timeouts
        """
        if self._plex_client is None:
            from plex.client import PlexClient
            self._plex_client = PlexClient(
                url=self.config.plex_url,
                token=self.config.plex_token,
                connect_timeout=self.config.plex_connect_timeout,
                read_timeout=self.config.plex_read_timeout,
            )
        return self._plex_client

    def _get_caches(self) -> tuple[Optional['PlexCache'], Optional['MatchCache']]:
        """
        Get or create cache instances (lazy initialization).

        Caches are only created when data_dir is set. When data_dir is None,
        returns (None, None) and processing continues without caching.

        Returns:
            Tuple of (PlexCache or None, MatchCache or None)
        """
        if self._library_cache is None and self.data_dir is not None:
            from plex.cache import PlexCache, MatchCache
            self._library_cache = PlexCache(self.data_dir)
            self._match_cache = MatchCache(self.data_dir)
            log_debug(f"Initialized caches at {self.data_dir}")
        return self._library_cache, self._match_cache

    def _log_cache_stats(self):
        """Log cache hit/miss statistics."""
        library_cache, match_cache = self._get_caches()
        if library_cache is not None:
            stats = library_cache.get_stats()
            total = stats.get('hits', 0) + stats.get('misses', 0)
            if total > 0:
                hit_rate = stats['hits'] / total * 100
                log_debug(f"Library cache: {hit_rate:.1f}% hit rate ({stats['hits']} hits, {stats['misses']} misses)")
        if match_cache is not None:
            stats = match_cache.get_stats()
            total = stats.get('hits', 0) + stats.get('misses', 0)
            if total > 0:
                hit_rate = stats['hits'] / total * 100
                log_info(f"Match cache: {hit_rate:.1f}% hit rate ({stats['hits']} hits, {stats['misses']} misses)")

    def _hydrate_job_from_stash(self, scene_id: int) -> dict:
        """Fetch full scene metadata/path from Stash GraphQL for deferred hook jobs."""
        import json
        import urllib.request

        stash_url = getattr(self.config, 'stash_url', None)
        if not stash_url:
            raise PermanentError(f"Job {scene_id} missing file path and stash_url is not configured")

        query = """
        query FindScene($id: ID!) {
            findScene(id: $id) {
                title
                details
                date
                director
                rating100
                files { path }
                studio { name }
                performers { name disambiguation }
                tags { name }
                paths { screenshot }
            }
        }
        """
        payload = {
            'query': query,
            'variables': {'id': str(scene_id)},
        }

        req = urllib.request.Request(
            f"{stash_url.rstrip('/')}/graphql",
            data=json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json'},
        )

        api_key = getattr(self.config, 'stash_api_key', None)
        if api_key:
            req.add_header('ApiKey', api_key)
        session_cookie = getattr(self.config, 'stash_session_cookie', None)
        if session_cookie:
            req.add_header('Cookie', session_cookie)

        with safe_urlopen(req, timeout=10) as resp:
            result = json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES).decode())

        scene = (result.get('data') or {}).get('findScene')
        if not scene:
            raise PermanentError(f"Scene {scene_id} not found in Stash during deferred hydration")

        from validation.scene_extractor import format_performer_name, get_scene_file_paths, parse_directors
        file_paths = get_scene_file_paths(scene)
        path = file_paths[0] if file_paths else None
        if not path:
            raise PermanentError(f"Scene {scene_id} has no file path during deferred hydration")

        studio = scene.get('studio') or {}
        with_disambiguation = getattr(self.config, 'performer_disambiguation', False) is True
        performers = [
            n for n in (
                format_performer_name(p, include_disambiguation=with_disambiguation)
                for p in (scene.get('performers') or [])
            ) if n
        ]
        tags = [t.get('name') for t in (scene.get('tags') or []) if isinstance(t, dict) and t.get('name')]
        paths = scene.get('paths') or {}
        screenshot = paths.get('screenshot') if isinstance(paths, dict) else None

        hydrated = {
            'path': path,
            'file_paths': file_paths,
            'title': scene.get('title'),
            'details': scene.get('details'),
            'date': scene.get('date'),
            'rating100': scene.get('rating100'),
            'studio': studio.get('name') if isinstance(studio, dict) else None,
            'performers': performers,
            'tags': tags,
            'director': parse_directors(scene.get('director')),
        }
        if screenshot:
            hydrated['poster_url'] = screenshot
            hydrated['background_url'] = screenshot
        return hydrated

    @staticmethod
    def _sections_to_search(sections, data):
        """Leave out the libraries a Plex-first listing showed don't hold the file.

        Sync All lists every file in the libraries it covers, so its jobs carry
        ``plex_listing``: the libraries listed and the ones holding the file.
        Searching the others would only look for a file that isn't there.
        Libraries outside the listing are searched as usual, and if nothing
        would be left the full list is kept.
        """
        listing = data.get('plex_listing') if isinstance(data, dict) else None
        if not isinstance(listing, dict):
            return sections
        listed = {str(n).casefold() for n in listing.get('libraries') or []}
        holding = {str(n).casefold() for n in listing.get('holding') or []}
        if not listed:
            return sections
        kept = [s for s in sections
                if s.title.casefold() not in listed or s.title.casefold() in holding]
        return kept or sections

    def _process_job(self, job: dict) -> Optional[str]:
        """
        Process a sync job by updating Plex metadata.

        Finds the Plex item matching the job's file path and updates
        its metadata based on the update_type.

        Args:
            job: Job dict with scene_id, update_type, data
                - scene_id: Stash scene ID
                - update_type: Type of update (e.g., 'metadata')
                - data: Dict containing 'path' and metadata fields

        Returns:
            Match confidence level ('high' or 'low'), or None if job failed

        Raises:
            TransientError: For retry-able errors (network, timeout)
            PermanentError: For permanent failures (missing path, bad data)
        """
        import time as _time
        _start_time = _time.perf_counter()
        _timings: dict[str, float] = {}

        def _mark(stage: str, started_at: float):
            _timings[stage] = _time.perf_counter() - started_at

        import socket
        import urllib.error

        from plex.exceptions import PlexTemporaryError, PlexPermanentError, PlexNotFound, translate_plex_exception
        from plex.matcher import find_plex_items_with_confidence
        from validation.obfuscation import obfuscate_path
        from sync_queue.operations import save_sync_timestamp

        _dbg = getattr(self.config, 'debug_logging', False)

        scene_id = job.get('scene_id')
        self._current_scene_id = scene_id
        data = job.get('data', {})
        file_path = data.get('path')

        if not file_path and scene_id is not None:
            try:
                hydrated = self._hydrate_job_from_stash(int(scene_id))
                data = {**hydrated, **data}
                job['data'] = data
                file_path = data.get('path')
                log_trace(f"Deferred hydration succeeded for scene {scene_id}")
            except PermanentError:
                # Genuinely permanent conditions raised inside _hydrate_job_from_stash
                # (missing stash_url, scene not found, no file path) — propagate as-is.
                raise
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 408, 429) or 500 <= e.code < 600:
                    log_warn(
                        f"Job {scene_id} hydration failed with transient HTTP {e.code}, "
                        f"will retry: {e}"
                    )
                    raise TransientError(
                        f"Job {scene_id} hydration failed with HTTP {e.code}: {e}"
                    ) from e
                log_error(f"Job {scene_id} hydration failed with permanent HTTP {e.code}: {e}")
                raise PermanentError(
                    f"Job {scene_id} missing file path and hydration failed: {e}"
                ) from e
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                log_warn(f"Job {scene_id} hydration failed with network error, will retry: {e}")
                raise TransientError(f"Job {scene_id} hydration failed: {e}") from e
            except Exception as e:
                log_error(
                    f"Job {scene_id} hydration failed with unrecognized error, "
                    f"treating as permanent: {e}"
                )
                raise PermanentError(f"Job {scene_id} missing file path and hydration failed: {e}") from e

        if not file_path:
            raise PermanentError(f"Job {scene_id} missing file path")

        if _dbg:
            log_info(f"[DEBUG] Processing scene {scene_id}, path: {obfuscate_path(file_path)}")

        try:
            _t = _time.perf_counter()
            client = self._get_plex_client()
            _mark('get_plex_client', _t)

            # Get library section(s) to search
            _t = _time.perf_counter()
            configured_libs = self.config.plex_libraries  # parsed comma-separated list
            if configured_libs:
                # Search only the configured libraries
                from plexapi.exceptions import NotFound as PlexApiNotFound
                sections = []
                not_found = []
                for lib_name in configured_libs:
                    try:
                        sections.append(client.server.library.section(lib_name))
                    except PlexApiNotFound:
                        not_found.append(lib_name)
                    except Exception as e:
                        resp = getattr(e, 'response', None)
                        if resp is not None and getattr(resp, 'status_code', None) == 404:
                            not_found.append(lib_name)
                        else:
                            raise
                if not_found:
                    log_warn(f"Libraries not found in Plex: {not_found}")
                if not sections:
                    raise PermanentError(f"None of the configured libraries found: {configured_libs}")
                log_trace(f"Searching {len(sections)} configured library(s): {[s.title for s in sections]}")
            else:
                # Search all libraries (slow)
                sections = client.server.library.sections()
                log_info(f"Searching all {len(sections)} libraries (set plex_library to speed up)")

            sections = self._sections_to_search(sections, data)
            if _dbg:
                log_info(f"[DEBUG] Searching {len(sections)} section(s): {[s.title for s in sections]}")
            _mark('resolve_sections', _t)

            # Get caches for optimized matching
            _t = _time.perf_counter()
            library_cache, match_cache = self._get_caches()
            _mark('get_caches', _t)

            # Path prefix mappings translate the Stash path to Plex's view of it,
            # so candidates can be compared by full path, not just filename.
            from shared_lib.prefix_path_map import parse_prefix_mappings
            from plex.matcher import expected_plex_paths, item_matches_path
            raw_path_map = getattr(self.config, 'plex_unmatched_path_map', None)
            path_mappings = parse_prefix_mappings(raw_path_map if isinstance(raw_path_map, str) else None)
            full_path_matching = getattr(self.config, 'full_path_matching', True) is not False

            # Search library sections, collect ALL candidates
            _t = _time.perf_counter()
            all_candidates = []
            # Track which library section each candidate belongs to, so we can
            # write the confirmed match to match_cache after metadata update succeeds.
            _section_by_candidate_key: dict = {}
            _path_by_candidate_key: dict = {}
            # A merged Stash scene has several files; any of them may be the
            # one Plex holds, so each is searched for.
            scene_file_paths = [p for p in (data.get('file_paths') or []) if p]
            if file_path not in scene_file_paths:
                scene_file_paths.insert(0, file_path)
            for stash_file in scene_file_paths:
                for section in sections:
                    try:
                        confidence, item, candidates = find_plex_items_with_confidence(
                            section,
                            stash_file,
                            library_cache=library_cache,
                            match_cache=match_cache,
                            debug_logging=_dbg,
                            path_mappings=path_mappings,
                            full_path_matching=full_path_matching,
                        )
                        all_candidates.extend(candidates)
                        for c in candidates:
                            _section_by_candidate_key.setdefault(c.key, section.title)
                            _path_by_candidate_key.setdefault(c.key, stash_file)
                        if _dbg:
                            log_info(f"[DEBUG] Section '{section.title}': {len(candidates)} candidate(s)")
                    except PlexNotFound:
                        if _dbg:
                            log_info(f"[DEBUG] Section '{section.title}': no match")
                        continue  # No match in this section, try next

            _mark('find_candidates', _t)

            # Deduplicate candidates (same item might be in multiple sections)
            seen_keys = set()
            unique_candidates = []
            for c in all_candidates:
                if c.key not in seen_keys:
                    seen_keys.add(c.key)
                    unique_candidates.append(c)

            if _dbg:
                log_info(f"[DEBUG] Dedup: {len(all_candidates)} total -> {len(unique_candidates)} unique candidate(s)")

            def _sync_confirmed(plex_item):
                _t = _time.perf_counter()
                self._update_metadata(plex_item, data, scene_id=scene_id)
                _mark('update_metadata', _t)
                # Write to match_cache AFTER metadata update succeeds.
                # This ensures the cache only records items that have been
                # fully synced. Writing before the update (as was previously
                # done inside find_plex_items_with_confidence) could cache
                # matches whose metadata was never pushed (e.g. process killed
                # mid-sync), causing subsequent cache-hits to find a Plex item
                # with auto-scanned metadata that "matches" an empty Stash
                # scene and silently skip the real metadata push.
                if match_cache is not None:
                    section_title = _section_by_candidate_key.get(plex_item.key)
                    if section_title:
                        item_key = getattr(plex_item, 'key', None) or str(getattr(plex_item, 'ratingKey', None))
                        if item_key:
                            match_cache.set_match(
                                section_title, _path_by_candidate_key.get(plex_item.key, file_path), item_key)

            # The same file can sit in more than one library (overlapping
            # library folders). When candidates are the Stash file itself by
            # full path, update each of them instead of treating the match as
            # ambiguous; same-named files elsewhere are dropped.
            exact_targets = []
            if full_path_matching and len(unique_candidates) > 1:
                expected_sets = [expected_plex_paths(p, path_mappings) for p in scene_file_paths]
                exact_targets = [
                    c for c in unique_candidates
                    if any(item_matches_path(c, expected) for expected in expected_sets)
                ]

            # Apply confidence scoring
            confidence = None
            if len(unique_candidates) == 0:
                raise PlexNotFound(f"Could not find Plex item for path: {obfuscate_path(file_path)}")
            elif exact_targets:
                confidence = 'high'
                if len(exact_targets) > 1:
                    log_info(f"Scene {scene_id} file is in {len(exact_targets)} Plex items, updating each")
                for plex_item in exact_targets:
                    if _dbg:
                        log_info(f"[DEBUG] HIGH confidence exact-path match: {plex_item.title}")
                    _sync_confirmed(plex_item)
            elif len(unique_candidates) == 1:
                # HIGH confidence - single unique match
                confidence = 'high'
                plex_item = unique_candidates[0]
                if _dbg:
                    log_info(f"[DEBUG] HIGH confidence match: {plex_item.title}")
                _sync_confirmed(plex_item)
            else:
                # LOW confidence - multiple matches
                confidence = 'low'
                paths = []
                for c in unique_candidates:
                    part_files = [
                        p.file for m in (c.media or []) for p in (m.parts or [])
                        if getattr(p, 'file', None)
                    ]
                    paths.append(', '.join(part_files) if part_files else c.key)
                obfuscated_paths = [
                    ', '.join(obfuscate_path(p) for p in path.split(', ')) if ', ' in path else obfuscate_path(path)
                    for path in paths
                ]
                if self.config.strict_matching:
                    log_warn(
                        f"LOW CONFIDENCE SKIPPED: scene {scene_id} "
                        f"Stash path: {obfuscate_path(file_path)} "
                        f"Plex candidates ({len(unique_candidates)}): {obfuscated_paths}"
                    )
                    raise PermanentError("Low confidence match skipped (strict_matching=true)")
                else:
                    plex_item = unique_candidates[0]
                    log_warn(
                        f"LOW CONFIDENCE SYNCED: scene {scene_id} "
                        f"Chosen: {obfuscated_paths[0]} "
                        f"Other candidates: {obfuscated_paths[1:]}"
                    )
                    _t = _time.perf_counter()
                    self._update_metadata(plex_item, data, scene_id=scene_id)
                    _mark('update_metadata', _t)

            # Update sync timestamp after successful sync
            if self.data_dir is not None:
                _t = _time.perf_counter()
                save_sync_timestamp(self.data_dir, scene_id, time.time())
                _mark('save_sync_timestamp', _t)

            # Log job processing time with stage breakdown
            _elapsed = _time.perf_counter() - _start_time
            if _elapsed >= 1.0:
                if _timings:
                    _parts = ", ".join(f"{k}={v:.3f}s" for k, v in sorted(_timings.items(), key=lambda x: x[1], reverse=True))
                    log_info(f"_process_job took {_elapsed:.3f}s [{_parts}]")
                else:
                    log_info(f"_process_job took {_elapsed:.3f}s")
            else:
                log_trace(f"_process_job took {_elapsed:.3f}s")

            return confidence

        except (PlexTemporaryError, PlexPermanentError, PlexNotFound, PermanentError):
            raise
        except Exception as e:
            raise translate_plex_exception(e)

    def _validate_edit_result(self, plex_item, expected_edits: dict) -> list:
        """
        Validate that edit actually applied expected values.

        Returns list of fields that may not have updated correctly.
        This catches silent failures where Plex accepts the request
        but doesn't apply the value (e.g., field limit exceeded).

        Args:
            plex_item: Plex item after reload
            expected_edits: Dict of edits that were sent (field.value -> value)

        Returns:
            List of issue descriptions for fields that may not have updated
        """
        issues = []
        for field_key, expected_value in expected_edits.items():
            # Skip locked fields and non-value fields
            if '.locked' in field_key or not expected_value:
                continue

            # Parse field name from "field.value" format
            field_name = field_key.replace('.value', '')

            # Map edit field names to actual plex_item attributes
            field_mapping = {
                'title': 'title',
                'studio': 'studio',
                'summary': 'summary',
                'tagline': 'tagline',
                'originallyAvailableAt': 'originallyAvailableAt',
            }

            attr_name = field_mapping.get(field_name)
            if not attr_name:
                continue

            actual_value = getattr(plex_item, attr_name, None)
            if attr_name == 'originallyAvailableAt' and hasattr(actual_value, 'strftime'):
                # Plex hands the date back as a datetime ('2024-03-16 00:00:00')
                actual_value = actual_value.strftime('%Y-%m-%d')

            # Convert to string for comparison (handle None)
            expected_str = str(expected_value) if expected_value else ''
            actual_str = str(actual_value) if actual_value else ''

            # Check if value matches (with tolerance for truncation/sanitization)
            # Compare first 50 chars to handle any server-side trimming
            if expected_str and actual_str:
                if expected_str[:50] != actual_str[:50]:
                    issues.append(
                        f"{field_name}: sent '{expected_str[:20]}...', "
                        f"got '{actual_str[:20]}...'"
                    )
            elif expected_str and not actual_str:
                issues.append(f"{field_name}: sent value but field is empty")

        return issues

    @staticmethod
    def _unpersisted_thumbs(plex_item, thumbs: dict) -> dict:
        """Name -> expected photo for actors Plex holds without that photo."""
        by_name = {
            (getattr(a, 'tag', None) or '').casefold(): getattr(a, 'thumb', None)
            for a in (getattr(plex_item, 'actors', None) or [])
        }
        return {
            name: url for name, url in thumbs.items()
            if name.casefold() in by_name and by_name[name.casefold()] != url
        }

    def _verify_actor_thumbs(self, plex_item, thumbs: dict, retry_edits: Optional[dict]) -> None:
        """Check each photo sent with the actors is on the item; retry once if not.

        Plex can keep an existing actor's old photo when only the thumb changes,
        so the actor is removed and written again, once. A photo that still
        doesn't stay is forgotten by the photo cache, so it isn't taken for a
        working one next time.
        """
        bad = self._unpersisted_thumbs(plex_item, thumbs)
        if not bad:
            return
        if retry_edits:
            log_debug(f"Performer photos did not persist for {list(bad)}; removing and re-adding once")
            try:
                plex_item.edit(**{'actor[].tag.tag-': ','.join(bad)})
                plex_item.edit(**retry_edits)
                plex_item.reload()
                bad = self._unpersisted_thumbs(plex_item, thumbs)
            except Exception as e:
                log_warn(f"Retry of performer photos failed: {e}")
        if not bad:
            return
        log_warn(f"Plex did not keep the photo for {list(bad)}; will choose again next sync")
        helper = getattr(self, '_performer_photos', None)
        for name, url in bad.items():
            try:
                if helper is not None:
                    helper.invalidate_assigned(name, url=url)
            except Exception as e:
                log_debug(f"Could not forget photo for {name}: {e}")

    def _verify_field_write(
        self, plex_item, result, field: str, attr: str, expected: list, success_log: str,
        thumbs: Optional[dict] = None, retry_edits: Optional[dict] = None,
    ) -> None:
        """
        Confirm a batched indexed-tag write (actors/genres) actually took.

        Plex can accept an indexed tag write and silently drop it on its next
        refresh when the field isn't locked. Called after the single deferred
        reload in _update_metadata for each pending performer/tag write, so we
        report the real outcome instead of assuming success from the absence
        of an exception at edit() time. The "Added N ..." success claim is only
        logged here, once the write is confirmed — never at edit() time.

        Args:
            plex_item: Plex item, already reloaded
            result: PartialSyncResult to record the verified outcome on
            field: Result field name ('performers' or 'tags')
            attr: plex_item attribute holding the tag objects ('actors' or 'genres')
            expected: Names that were sent in this write and must now be present
            success_log: Message to log at info level once the write is confirmed
        """
        if thumbs:
            self._verify_actor_thumbs(plex_item, thumbs, retry_edits)
        actual = [t.tag for t in getattr(plex_item, attr, [])]
        # Plex keeps the spelling of a name it already had ('Pool party' for
        # 'Pool Party'), so the check ignores case.
        present = {name.casefold() for name in actual}
        missing = [name for name in expected if name.casefold() not in present]
        if missing:
            log_warn(
                f"Verification failed for {field}: expected {expected} to be present "
                f"after write, but {missing} missing (actual: {actual})"
            )
            result.add_warning(
                field,
                RuntimeError(
                    f"Expected {field} {expected} not found after write; "
                    f"missing: {missing}, actual: {actual}"
                ),
            )
        else:
            log_info(success_log)
            result.add_success(field)

    def _update_metadata(self, plex_item, data: dict, scene_id=None):
        """
        Update Plex item metadata from sync job data with granular error handling.

        Implements LOCKED user decision: When Stash provides None/empty for an
        optional field, the existing Plex value is CLEARED (not preserved).
        When a field key is NOT in the data dict, the existing value is preserved.

        Non-critical field failures (performers, tags, poster, background, collection)
        are logged as warnings but don't fail the overall sync. Critical field failures
        (core metadata edit) propagate and fail the job.

        Args:
            plex_item: Plex Video item to update
            data: Dict containing metadata fields (title, studio, details, etc.)
            scene_id: Stash scene id, used to look up the studio when its
                cleaned-up name no longer matches Stash's

        Returns:
            PartialSyncResult tracking which fields succeeded and which had warnings
        """
        from validation.errors import PartialSyncResult

        _dbg = getattr(self.config, 'debug_logging', False)
        result = PartialSyncResult()

        if not getattr(self.config, 'sync_master', True):
            log_debug("Master sync toggle is OFF - skipping all field syncs")
            return result

        # Phase 1: Build and apply core text field edits (CRITICAL - failure propagates)
        edits = self._build_core_edits(plex_item, data)
        _needs_reload = False
        if edits:
            if _dbg:
                log_info(f"[DEBUG] Metadata edits: {edits}")
            else:
                log_debug(f"Updating fields: {list(edits.keys())}")
            plex_item.edit(**edits)
            _needs_reload = True
            mode = "preserved" if self.config.preserve_plex_edits else "overwrite"
            log_info(f"Updated metadata ({mode} mode): {plex_item.title}")
            result.add_success('metadata')
        else:
            if _dbg:
                # Log what was compared so we can diagnose "no-op" syncs
                fields_in_data = [k for k in ('title', 'studio', 'details', 'summary', 'tagline', 'date') if k in data]
                log_info(f"[DEBUG] No core edits for '{plex_item.title}' — "
                         f"data keys present: {fields_in_data}, "
                         f"plex title='{plex_item.title}', stash title='{data.get('title', '<missing>')}'")
            else:
                log_trace(f"No metadata fields to update for: {plex_item.title}")

        # Phase 2: Non-critical field syncs (failures logged as warnings)
        # pending_verifications collects add-path writes (performers/tags) whose
        # success can't be confirmed until after the single deferred reload below.
        _pending_verifications: list = []

        if getattr(self.config, 'sync_poster', True) and data.get('poster_url'):
            has_poster = isinstance(getattr(plex_item, 'thumb', None), str) and bool(plex_item.thumb)
            if self.config.preserve_plex_edits and has_poster:
                log_trace("Preserving existing Plex poster (preserve_plex_edits=True)")
            else:
                self._upload_image(
                    plex_item, data['poster_url'], plex_item.uploadPoster, 'poster', result, _dbg,
                    transform=self._poster_transform())

        background_url = data.get('background_url')
        if is_stash_scene_preview_url(background_url):
            # Queued before the background became the screenshot: the preview
            # is a video, so use the screenshot (the poster) instead.
            background_url = data.get('poster_url')
        if getattr(self.config, 'sync_background', True) and background_url:
            has_art = isinstance(getattr(plex_item, 'art', None), str) and bool(plex_item.art)
            if self.config.preserve_plex_edits and has_art:
                log_trace("Preserving existing Plex background (preserve_plex_edits=True)")
            else:
                self._upload_image(
                    plex_item, background_url, plex_item.uploadArt, 'background', result, _dbg)

        # After the poster: a performer photo that has to be uploaded goes up
        # as an extra poster of the scene, and the scene's own poster must be
        # in place to be put back.
        if getattr(self.config, 'sync_performers', True) and 'performers' in data:
            _needs_reload |= self._sync_performers(plex_item, data, result, _dbg, _pending_verifications)

        if getattr(self.config, 'sync_tags', True) and 'tags' in data:
            _needs_reload |= self._sync_tags(plex_item, data, result, _dbg, _pending_verifications)

        if getattr(self.config, 'sync_director', False) and 'director' in data:
            _needs_reload |= self._sync_director(plex_item, data, result, _dbg, _pending_verifications)

        if getattr(self.config, 'sync_collection', True) and 'studio' in data:
            _needs_reload |= self._sync_collection(plex_item, data, result, scene_id=scene_id)

        if 'rating100' in data and data['rating100'] is not None and getattr(self.config, 'sync_master', True):
            plex_rating = round(data['rating100'] / 10.0, 1)
            current_rating = getattr(plex_item, 'userRating', None)
            has_existing_rating = isinstance(current_rating, (int, float)) and current_rating != 0
            if self.config.preserve_plex_edits and has_existing_rating:
                log_trace(f"Preserving existing Plex rating {current_rating} (preserve_plex_edits=True)")
            elif isinstance(current_rating, (int, float)) and current_rating == plex_rating:
                log_trace(f"Plex rating already {plex_rating}, skipping")
            else:
                try:
                    plex_item.rate(plex_rating)
                    log_debug(f"Set Plex rating to {plex_rating} (from rating100={data['rating100']})")
                    result.add_success('rating')
                except Exception as e:
                    log_warn(f"Failed to sync rating: {e}")
                    result.add_warning('rating', e)

        # Single deferred reload after all edits (reduces HTTP roundtrips from up to 6 to 1)
        if _needs_reload:
            try:
                plex_item.reload()
                if edits:
                    validation_issues = self._validate_edit_result(plex_item, edits)
                    if validation_issues:
                        log_warn(f"Edit validation issues after reload: {validation_issues}")
                # Confirm batched actor/genre writes actually took before claiming
                # success — Plex can accept the edit and silently drop it on refresh.
                for pending in _pending_verifications:
                    self._verify_field_write(plex_item, result, **pending)
            except Exception as e:
                log_debug(f"Post-edit reload failed (edits already applied): {e}")
                for pending in _pending_verifications:
                    log_warn(
                        f"Could not verify {pending['field']} write — reload failed: {e}"
                    )
                    result.add_warning(
                        pending['field'],
                        RuntimeError(f"Could not verify {pending['field']} write after reload failure: {e}"),
                    )

        if result.has_warnings:
            log_warn(f"Partial sync for {plex_item.title}: {result.warning_summary}")

        return result

    def _build_core_edits(self, plex_item, data: dict) -> dict:
        """Build dict of core text field edits (title, studio, summary, tagline, date).

        LOCKED DECISION: Missing optional fields clear existing Plex values.
        - If key exists AND value is None/empty -> CLEAR (set to '')
        - If key exists AND value is present -> sanitize and set
        - If key does NOT exist in data dict -> do nothing (preserve)
        """
        from validation.limits import (
            MAX_TITLE_LENGTH, MAX_STUDIO_LENGTH, MAX_SUMMARY_LENGTH, MAX_TAGLINE_LENGTH,
        )
        from validation.sanitizers import sanitize_for_plex

        edits = {}

        # Title (always synced — no toggle)
        # NEVER clear a Plex title to empty — an empty title in Stash usually means
        # the scene was just scanned and not yet identified. Clearing Plex's
        # auto-generated title would leave the item nameless.
        if 'title' in data:
            title_value = data.get('title')
            if title_value is None or title_value == '':
                # Stash has no title — preserve whatever Plex already has.
                # This prevents race conditions where Scene.Update.Post fires
                # before identification completes.
                log_debug("Stash title is empty — preserving existing Plex title")
            else:
                sanitized = sanitize_for_plex(title_value, max_length=MAX_TITLE_LENGTH)
                if not self.config.preserve_plex_edits or not plex_item.title:
                    if (plex_item.title or '') != sanitized:
                        edits['title.value'] = sanitized

        # Studio
        if getattr(self.config, 'sync_studio', True) and 'studio' in data:
            studio_value = data.get('studio')
            if studio_value is None or studio_value == '':
                if not self.config.preserve_plex_edits and plex_item.studio:
                    edits['studio.value'] = ''
                    log_debug("Clearing studio (Stash value is empty)")
            else:
                sanitized = sanitize_for_plex(studio_value, max_length=MAX_STUDIO_LENGTH)
                if not self.config.preserve_plex_edits or not plex_item.studio:
                    if (plex_item.studio or '') != sanitized:
                        edits['studio.value'] = sanitized

        # Summary (Stash 'details' -> Plex 'summary')
        if getattr(self.config, 'sync_summary', True):
            has_summary_key = 'details' in data or 'summary' in data
            if has_summary_key:
                summary_value = data.get('details') or data.get('summary')
                if summary_value is None or summary_value == '':
                    if not self.config.preserve_plex_edits and plex_item.summary:
                        edits['summary.value'] = ''
                        log_debug("Clearing summary (Stash value is empty)")
                else:
                    sanitized = sanitize_for_plex(summary_value, max_length=MAX_SUMMARY_LENGTH)
                    if not self.config.preserve_plex_edits or not plex_item.summary:
                        if (plex_item.summary or '') != sanitized:
                            edits['summary.value'] = sanitized

        # Tagline
        if getattr(self.config, 'sync_tagline', True) and 'tagline' in data:
            tagline_value = data.get('tagline')
            if tagline_value is None or tagline_value == '':
                if not self.config.preserve_plex_edits and getattr(plex_item, 'tagline', None):
                    edits['tagline.value'] = ''
                    log_debug("Clearing tagline (Stash value is empty)")
            else:
                sanitized = sanitize_for_plex(tagline_value, max_length=MAX_TAGLINE_LENGTH)
                if not self.config.preserve_plex_edits or not getattr(plex_item, 'tagline', None):
                    if (getattr(plex_item, 'tagline', '') or '') != sanitized:
                        edits['tagline.value'] = sanitized

        # Date
        if getattr(self.config, 'sync_date', True) and 'date' in data:
            date_value = data.get('date')
            if date_value is None or date_value == '':
                if not self.config.preserve_plex_edits and getattr(plex_item, 'originallyAvailableAt', None):
                    edits['originallyAvailableAt.value'] = ''
                    log_debug("Clearing date (Stash value is empty)")
            else:
                if not self.config.preserve_plex_edits or not getattr(plex_item, 'originallyAvailableAt', None):
                    current_date = getattr(plex_item, 'originallyAvailableAt', None)
                    current_date_str = current_date.strftime('%Y-%m-%d') if current_date else ''
                    if current_date_str != (date_value or ''):
                        edits['originallyAvailableAt.value'] = date_value

        # Lock every core field we edited so Plex does not overwrite or clear it
        # on a subsequent metadata refresh/agent pass.
        for key in list(edits):
            if key.endswith('.value'):
                edits[f"{key[:-len('.value')]}.locked"] = 1

        return edits

    def _sync_performers(self, plex_item, data: dict, result, _dbg: bool, pending_verifications: list) -> bool:
        """Sync performers as Plex actors. Returns True if reload needed.

        LOCKED: If 'performers' key exists with empty/None, clear all actors.

        Args:
            pending_verifications: Mutable list this appends to when it writes new
                actor values, so the caller can verify the write took after the
                single deferred reload instead of assuming success from a lack of
                exception.
        """
        from validation.limits import MAX_PERFORMER_NAME_LENGTH, MAX_PERFORMERS
        from validation.sanitizers import sanitize_for_plex

        current_actors_raw = getattr(plex_item, 'actors', None)
        current_actors = (
            [actor.tag for actor in current_actors_raw]
            if isinstance(current_actors_raw, (list, tuple))
            else []
        )
        # Photos Plex has now, by name. Rewriting the actor list without them
        # clears them, so they are sent back with the names.
        current_photos = {}
        if isinstance(current_actors_raw, (list, tuple)):
            for actor in current_actors_raw:
                thumb = getattr(actor, 'thumb', None)
                # Plex accepts only http(s) addresses for a performer photo,
                # so anything else would make the whole write fail.
                if isinstance(thumb, str) and thumb.startswith(('http://', 'https://')):
                    current_photos[actor.tag.casefold()] = thumb

        if self.config.preserve_plex_edits and current_actors:
            # The list stays as it is; only photos Plex can't show are fixed.
            try:
                photos = self._choose_performer_photos(plex_item, current_actors, current_photos)
                if not photos:
                    log_trace("Preserving existing Plex performers (preserve_plex_edits=True)")
                    return False
                actor_edits = self._actor_edits(current_actors, photos, current_photos)
                plex_item.edit(**actor_edits)
                log_info(f"Set performer photos for {', '.join(photos)}")
                pending_verifications.append({
                    'field': 'performers', 'attr': 'actors', 'expected': [],
                    'success_log': f"Verified performer photos for {', '.join(photos)}",
                    'thumbs': dict(photos),
                    'retry_edits': actor_edits,
                })
                return True
            except Exception as e:
                log_warn(f" Failed to set performer photos: {e}")
                result.add_warning('performers', e)
                return False

        performers = data.get('performers')
        if performers is None or performers == []:
            try:
                clear_edits = {'actor.locked': 1}
                if current_actors:
                    clear_edits['actor[].tag.tag-'] = ','.join(current_actors)
                plex_item.edit(**clear_edits)
                log_debug("Clearing performers (Stash value is empty)")
                result.add_success('performers')
                return True
            except Exception as e:
                log_warn(f" Failed to clear performers: {e}")
                result.add_warning('performers', e)
                return False

        if not performers:
            return False

        try:
            sanitized = [sanitize_for_plex(p, max_length=MAX_PERFORMER_NAME_LENGTH) for p in performers]
            # Plex treats performer names case-insensitively, server-wide.
            sanitized = list({p.casefold(): p for p in reversed(sanitized)}.values())[::-1]
            if len(sanitized) > MAX_PERFORMERS:
                log_warn(f"Truncating performers list from {len(sanitized)} to {MAX_PERFORMERS}")
                sanitized = sanitized[:MAX_PERFORMERS]

            wanted = {p.casefold() for p in sanitized}
            have = {a.casefold() for a in current_actors}
            removed = [a for a in current_actors if a.casefold() not in wanted] if not self.config.preserve_plex_edits else []
            new_performers = [p for p in sanitized if p.casefold() not in have]
            photos = self._choose_performer_photos(plex_item, sanitized, current_photos)

            if _dbg:
                log_info(f"[DEBUG] Performers: current={current_actors}, new={new_performers}, removed={removed}, "
                         f"new photos={list(photos)}")

            if new_performers or removed or photos:
                actor_edits = self._actor_edits(sanitized, photos, current_photos)
                if removed:
                    actor_edits['actor[].tag.tag-'] = ','.join(removed)
                plex_item.edit(**actor_edits)
                if photos:
                    log_info(f"Set performer photos for {', '.join(photos)}")
                if new_performers or photos:
                    log_trace(f"Wrote {len(new_performers)} performers, pending verification: {new_performers}")
                    pending_verifications.append({
                        'field': 'performers', 'attr': 'actors', 'expected': new_performers,
                        'success_log': (
                            f"Added {len(new_performers)} performers: {new_performers}"
                            if new_performers else f"Verified performer photos for {', '.join(photos)}"
                        ),
                        'thumbs': dict(photos),
                        'retry_edits': {k: v for k, v in actor_edits.items() if k != 'actor[].tag.tag-'},
                    })
                else:
                    if removed:
                        log_debug(f"Removed {len(removed)} stale performers: {removed}")
                    result.add_success('performers')
                return True
            else:
                log_trace(f"Performers already in Plex: {sanitized}")
                result.add_success('performers')
                return False
        except Exception as e:
            log_warn(f" Failed to sync performers: {e}")
            result.add_warning('performers', e)
            return False

    def _poster_transform(self):
        """The function that turns a screenshot into a poster, or None to upload it as is."""
        if getattr(self.config, 'poster_style', 'fit') != 'fit':
            return None
        from plex import collection_art
        if not collection_art.available():
            if not getattr(self, '_warned_no_pillow', False):
                log_warn("poster_style is 'fit' but Pillow is not installed; "
                         "uploading screenshots as they are (Plex will crop them)")
                self._warned_no_pillow = True
            return None
        visibility = getattr(self.config, 'poster_backdrop_visibility',
                             collection_art.DEFAULT_BACKDROP_VISIBILITY)
        return lambda data: collection_art.fit_poster(data, visibility=visibility)

    @staticmethod
    def _actor_edits(names: list, photos: dict, current_photos: dict) -> dict:
        """The edit that writes names in order, each with its new or current photo."""
        edits = {}
        for i, name in enumerate(names):
            edits[f'actor[{i}].tag.tag'] = name
            thumb = photos.get(name) or current_photos.get(name.casefold())
            if thumb:
                edits[f'actor[{i}].tag.thumb'] = thumb
        edits['actor.locked'] = 1
        return edits

    def _choose_performer_photos(self, plex_item, names: list, current_photos: dict) -> dict:
        """New photos for performers whose Plex photo is missing or can't be shown.

        current_photos (by casefolded name) gains the photos Plex already holds
        for performers the item doesn't list yet, so they are sent back with
        the names. Never fails the performer sync: on any error, no photos
        change.
        """
        mode = getattr(self.config, 'performer_photos', 'auto')
        if mode not in ('auto', 'stash-box', 'off') or not names:
            return {}
        try:
            helper = getattr(self, '_performer_photos', None)
            if helper is None or helper.mode != mode:
                from plex.performer_photos import PerformerPhotos
                helper = PerformerPhotos(
                    self._stash_graphql, self._fetch_stash_image,
                    data_dir=getattr(self, 'data_dir', None), mode=mode,
                    include_disambiguation=getattr(self.config, 'performer_disambiguation', False) is True)
                self._performer_photos = helper
            if mode == 'off':
                # Photos are left alone, which means sending each performer
                # the item doesn't list yet with the photo Plex already holds.
                if any(n.casefold() not in current_photos for n in names):
                    helper.fill_known(plex_item._server, names, current_photos)
                return {}
            from validation.limits import MAX_PERFORMER_NAME_LENGTH
            from validation.sanitizers import sanitize_for_plex
            return helper.choose(
                plex_item, getattr(self, '_current_scene_id', None), names, current_photos,
                canon=lambda n: sanitize_for_plex(n, max_length=MAX_PERFORMER_NAME_LENGTH))
        except Exception as e:
            log_warn(f"Could not set performer photos: {e}")
            return {}

    def _stash_graphql(self, query: str, variables: dict) -> dict:
        """Run a query against Stash and return its data (raises on failure)."""
        import json
        import urllib.request

        stash_url = getattr(self.config, 'stash_url', None)
        if not stash_url:
            raise RuntimeError("stash_url is not configured")
        req = urllib.request.Request(
            f"{stash_url.rstrip('/')}/graphql",
            data=json.dumps({'query': query, 'variables': variables}).encode(),
            headers={'Content-Type': 'application/json'},
        )
        api_key = getattr(self.config, 'stash_api_key', None)
        if api_key:
            req.add_header('ApiKey', api_key)
        session_cookie = getattr(self.config, 'stash_session_cookie', None)
        if session_cookie:
            req.add_header('Cookie', session_cookie)
        with safe_urlopen(req, timeout=15) as resp:
            body = json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES).decode())
        if body.get('errors') and not body.get('data'):
            raise RuntimeError(body['errors'][0].get('message', 'Stash query failed'))
        return body.get('data') or {}

    def _upload_image(self, plex_item, url: str, upload_fn, field_name: str, result, _dbg: bool,
                      transform=None):
        """Download image from Stash and upload to Plex.

        Args:
            plex_item: Plex Video item
            url: Stash image URL
            upload_fn: Plex upload method (uploadPoster or uploadArt)
            field_name: Field name for result tracking ('poster' or 'background')
            result: PartialSyncResult to record outcome
            _dbg: Debug logging flag
            transform: Optional function from image bytes to new image bytes
                (None when it can't read them, and the original is uploaded)
        """
        try:
            if _dbg:
                log_info(f"[DEBUG] Fetching {field_name} image from Stash")
            image_data = self._fetch_stash_image(url)
            if image_data and not image_kind(image_data):
                # Plex stores whatever it's given and then fails to decode it
                # ("UltraBlurProcessor: Failed to decode image data").
                stash_url = getattr(self.config, 'stash_url', None)
                safe_url = redact_url_credentials(resolve_stash_asset_url(url, stash_url))
                what = _describe_non_image(image_data)
                log_warn(f" Not uploading {field_name}: Stash returned {what}, not an image (url={safe_url})")
                result.add_warning(field_name, ValueError(f"Stash returned {what}, not an image"))
            elif image_data:
                if transform is not None:
                    transformed = transform(image_data)
                    if transformed:
                        image_data = transformed
                    else:
                        log_debug(f"Could not reshape {field_name} image, uploading it unchanged")
                kind = image_kind(image_data)
                if kind not in _PLEX_SAFE_IMAGE_KINDS:
                    converted = to_jpeg(image_data)
                    if converted:
                        log_debug(f"Converted {field_name} from {kind} to JPEG for Plex")
                        image_data = converted
                    elif not pillow_available():
                        # Once per run: without Pillow every such image is affected.
                        if not getattr(self, '_warned_no_pillow_convert', False):
                            log_warn(f"Pillow isn't installed, so {kind} images go to Plex as they are and "
                                     f"Plex may fail to read them ('Failed to decode image data'). "
                                     f"Task runs install it; to add it now: pip install Pillow")
                            self._warned_no_pillow_convert = True
                    else:
                        log_warn(f" Could not convert {field_name} from {kind} to JPEG; uploading it as it is, "
                                 f"and Plex may fail to read it")
                import tempfile
                import os
                with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as f:
                    f.write(image_data)
                    temp_path = f.name
                try:
                    upload_fn(filepath=temp_path)
                    log_debug(f"Uploaded {field_name} ({len(image_data)} bytes)")
                    result.add_success(field_name)
                finally:
                    os.unlink(temp_path)
            else:
                result.add_warning(field_name, ValueError("No image data returned from Stash"))
        except Exception as e:
            stash_url = getattr(self.config, 'stash_url', None)
            safe_url = redact_url_credentials(resolve_stash_asset_url(url, stash_url))
            log_warn(f" Failed to upload {field_name}: {e} (url={safe_url})")
            result.add_warning(field_name, e)

    def _sync_tags(self, plex_item, data: dict, result, _dbg: bool, pending_verifications: list) -> bool:
        """Sync tags as Plex genres. Returns True if reload needed.

        LOCKED: If 'tags' key exists with empty/None, clear all genres.

        Args:
            pending_verifications: Mutable list this appends to when it writes new
                genre values, so the caller can verify the write took after the
                single deferred reload instead of assuming success from a lack of
                exception.
        """
        from validation.limits import MAX_TAG_NAME_LENGTH, MAX_TAGS
        from validation.sanitizers import sanitize_for_plex

        current_genres_raw = getattr(plex_item, 'genres', None)
        current_genres = (
            [g.tag for g in current_genres_raw]
            if isinstance(current_genres_raw, (list, tuple))
            else []
        )

        if self.config.preserve_plex_edits and current_genres:
            log_trace("Preserving existing Plex tags (preserve_plex_edits=True)")
            return False

        max_tags = getattr(self.config, 'max_tags', MAX_TAGS)
        tags = data.get('tags')

        if tags is None or tags == []:
            try:
                clear_edits = {'genre.locked': 1}
                if current_genres:
                    clear_edits['genre[].tag.tag-'] = ','.join(current_genres)
                plex_item.edit(**clear_edits)
                log_debug("Clearing tags (Stash value is empty)")
                result.add_success('tags')
                return True
            except Exception as e:
                log_warn(f" Failed to clear tags: {e}")
                result.add_warning('tags', e)
                return False

        if not tags:
            return False

        try:
            sanitized = [sanitize_for_plex(t, max_length=MAX_TAG_NAME_LENGTH) for t in tags]
            # Plex treats tag names case-insensitively, server-wide: an
            # existing 'Pool party' is what a write of 'Pool Party' links to.
            sanitized = list({t.casefold(): t for t in reversed(sanitized)}.values())[::-1]
            if len(sanitized) > max_tags:
                log_warn(f"Truncating tags list from {len(sanitized)} to {max_tags}")
                sanitized = sanitized[:max_tags]

            if _dbg:
                log_info(f"[DEBUG] Tags: current={current_genres}, new_from_stash={sanitized}")
            wanted = {t.casefold() for t in sanitized}
            have = {g.casefold() for g in current_genres}
            removed = [g for g in current_genres if g.casefold() not in wanted] if not self.config.preserve_plex_edits else []
            new_tags = [t for t in sanitized if t.casefold() not in have]

            if new_tags or removed:
                genre_edits = {f'genre[{i}].tag.tag': name for i, name in enumerate(sanitized)}
                if removed:
                    genre_edits['genre[].tag.tag-'] = ','.join(removed)
                genre_edits['genre.locked'] = 1
                plex_item.edit(**genre_edits)
                if new_tags:
                    log_trace(f"Wrote {len(new_tags)} tags, pending verification: {new_tags}")
                    pending_verifications.append({
                        'field': 'tags', 'attr': 'genres', 'expected': new_tags,
                        'success_log': f"Added {len(new_tags)} tags as genres: {new_tags}",
                    })
                else:
                    log_debug(f"Removed {len(removed)} stale tags: {removed}")
                    result.add_success('tags')
                return True
            else:
                log_trace(f"Tags already in Plex: {sanitized}")
                result.add_success('tags')
                return False
        except Exception as e:
            log_warn(f" Failed to sync tags: {e}")
            result.add_warning('tags', e)
            return False

    def _sync_director(self, plex_item, data: dict, result, _dbg: bool, pending_verifications: list) -> bool:
        """Sync Stash scene director(s) to Plex directors (indexed tag edit + verification).

        Returns True if Plex item was edited and needs reload.
        """
        from validation.limits import MAX_DIRECTOR_NAME_LENGTH, MAX_DIRECTORS
        from validation.sanitizers import sanitize_for_plex
        from validation.scene_extractor import parse_directors

        current_directors_raw = getattr(plex_item, 'directors', None)
        current_directors = (
            [d.tag for d in current_directors_raw]
            if isinstance(current_directors_raw, (list, tuple))
            else []
        )

        if self.config.preserve_plex_edits and current_directors:
            log_trace("Preserving existing Plex directors (preserve_plex_edits=True)")
            return False

        directors = parse_directors(data.get('director'))

        if not directors:
            if not current_directors:
                return False
            try:
                clear_edits = {
                    'director.locked': 1,
                    'director[].tag.tag-': ','.join(current_directors),
                }
                plex_item.edit(**clear_edits)
                log_debug("Clearing directors (Stash value is empty)")
                result.add_success('director')
                return True
            except Exception as e:
                log_warn(f" Failed to clear directors: {e}")
                result.add_warning('director', e)
                return False

        try:
            sanitized = [
                sanitize_for_plex(d, max_length=MAX_DIRECTOR_NAME_LENGTH)
                for d in directors
            ]
            sanitized = [d for d in sanitized if d]
            sanitized = list({d.casefold(): d for d in reversed(sanitized)}.values())[::-1]
            if len(sanitized) > MAX_DIRECTORS:
                log_warn(f"Truncating directors list from {len(sanitized)} to {MAX_DIRECTORS}")
                sanitized = sanitized[:MAX_DIRECTORS]

            if not sanitized:
                return False

            if _dbg:
                log_info(f"[DEBUG] Directors: current={current_directors}, new_from_stash={sanitized}")
            wanted = {d.casefold() for d in sanitized}
            have = {d.casefold() for d in current_directors}
            removed = (
                [d for d in current_directors if d.casefold() not in wanted]
                if not self.config.preserve_plex_edits
                else []
            )
            new_directors = [d for d in sanitized if d.casefold() not in have]

            if new_directors or removed:
                director_edits = {f'director[{i}].tag.tag': name for i, name in enumerate(sanitized)}
                if removed:
                    director_edits['director[].tag.tag-'] = ','.join(removed)
                director_edits['director.locked'] = 1
                plex_item.edit(**director_edits)
                if new_directors:
                    log_trace(f"Wrote {len(new_directors)} director(s), pending verification: {new_directors}")
                    pending_verifications.append({
                        'field': 'director',
                        'attr': 'directors',
                        'expected': new_directors,
                        'success_log': f"Added {len(new_directors)} director(s): {new_directors}",
                    })
                else:
                    log_debug(f"Removed {len(removed)} stale director(s): {removed}")
                    result.add_success('director')
                return True
            else:
                log_trace(f"Directors already in Plex: {sanitized}")
                result.add_success('director')
                return False
        except Exception as e:
            log_warn(f" Failed to sync director: {e}")
            result.add_warning('director', e)
            return False

    def _get_studio_collections(self):
        """The StudioCollections helper, created on first use."""
        if self._studio_collections is None:
            from worker.studio_collections import StudioCollections
            self._studio_collections = StudioCollections(
                self.config, self.data_dir, self._fetch_stash_image)
        return self._studio_collections

    def _sync_collection(self, plex_item, data: dict, result, scene_id=None) -> bool:
        """Put the item in its studio (and optionally network) collections.

        Returns True if reload needed.

        LOCKED: If 'studio' key exists with empty/None, clear the collection
        field (mirrors _sync_performers/_sync_tags "key present but empty =
        clear" contract). Called only when 'studio' is present in data.

        Collection names compare case-insensitively, as Plex's tags do. After
        the item is placed, the collections' summary and poster are filled in
        from Stash (see worker/studio_collections.py), and collections the
        plugin manages that the item's removal left empty are deleted.
        """
        current_collections_raw = getattr(plex_item, 'collections', None)
        current_collections = (
            [c.tag for c in current_collections_raw]
            if isinstance(current_collections_raw, (list, tuple))
            else []
        )

        if self.config.preserve_plex_edits and current_collections:
            # Membership is left as it is, but the collections the item is
            # already in that the plugin would put it in still get dressed.
            log_trace("Preserving existing Plex collection (preserve_plex_edits=True)")
            studio = data.get('studio')
            if studio:
                try:
                    collections = self._get_studio_collections()
                    plan = collections.plan(studio, scene_id=scene_id)
                    collections.dress(plex_item, plan.only(current_collections))
                except Exception as e:
                    log_warn(f" Failed to set collection details: {e}")
            return False

        studio = data.get('studio')
        if not studio:
            try:
                # Only the plugin's own collections are taken off; the
                # user's stay.
                removed = (
                    self._get_studio_collections().managed(plex_item, current_collections)
                    if current_collections else []
                )
                clear_edits = {'collection.locked': 1}
                if removed:
                    clear_edits['collection[].tag.tag-'] = ','.join(removed)
                plex_item.edit(**clear_edits)
                log_debug("Clearing collection (Stash studio is empty)")
                result.add_success('collection')
            except Exception as e:
                log_warn(f" Failed to clear collection: {e}")
                result.add_warning('collection', e)
                return False
            self._tidy_collections(plex_item, removed)
            return True

        collections = self._get_studio_collections()
        try:
            plan = collections.plan(studio, scene_id=scene_id)
            desired = list(plan.names)
            desired_keys = {name.casefold() for name in desired}
            current_keys = {name.casefold() for name in current_collections}
            others = [c for c in current_collections if c.casefold() not in desired_keys]
            # Only the plugin's own collections are taken off; collections the
            # user made stay. An incomplete plan (studio not found in Stash)
            # doesn't know the network collection, so then nothing is taken off.
            removed = collections.managed(plex_item, others) if plan.complete and others else []
            kept = [c for c in others if c not in removed]
            missing = [name for name in desired if name.casefold() not in current_keys]
            needs_reload = False
            if missing or removed:
                # The collections kept are sent too, so they stay whether
                # Plex adds to the item's list or replaces it.
                coll_edits = {f'collection[{i}].tag.tag': name for i, name in enumerate(desired + kept)}
                if removed:
                    coll_edits['collection[].tag.tag-'] = ','.join(removed)
                coll_edits['collection.locked'] = 1
                plex_item.edit(**coll_edits)
                log_debug(f"Added to collection: {', '.join(desired)}")
                needs_reload = True
            else:
                log_trace(f"Already in collection: {', '.join(desired)}")
            result.add_success('collection')
        except Exception as e:
            log_warn(f" Failed to add to collection: {e}")
            result.add_warning('collection', e)
            return False

        try:
            collections.dress(plex_item, plan)
        except Exception as e:
            log_warn(f" Failed to set collection details: {e}")
        self._tidy_collections(plex_item, removed)
        return needs_reload

    def _tidy_collections(self, plex_item, removed: list) -> None:
        """Delete plugin-managed collections the item's removal left empty."""
        if not removed:
            return
        try:
            self._get_studio_collections().remove_if_empty(plex_item, removed)
        except Exception as e:
            log_debug(f"Collection tidy-up failed (non-fatal): {e}")
