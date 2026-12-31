"""
Hook handlers for fast event capture.

Implements <100ms event handlers that enqueue jobs for background processing.
Includes metadata validation before enqueueing.
"""

import time
from typing import Optional, TYPE_CHECKING

from shared.log import create_logger
log_trace, log_debug, log_info, log_warn, log_error = create_logger("Hook")

if TYPE_CHECKING:
    from sync_queue.manager import QueueManager

try:
    from validation.metadata import validate_metadata
except ImportError:
    validate_metadata = None

try:
    from validation.quality import has_meaningful_metadata
except ImportError:
    # Fallback: inline gate if validation package unavailable
    def has_meaningful_metadata(data: dict) -> bool:  # type: ignore[misc]
        return any([data.get('studio'), data.get('performers'),
                    data.get('tags'), data.get('details'), data.get('date')])


# GraphQL query for fetching complete scene metadata
# stashapi's find_scene uses a minimal fragment that only returns id for nested objects
SCENE_QUERY = """
query FindScene($id: ID!) {
    findScene(id: $id) {
        id
        title
        details
        date
        director
        rating100
        files {
            path
        }
        studio {
            id
            name
        }
        performers {
            id
            name
            disambiguation
        }
        tags {
            id
            name
        }
        paths {
            screenshot
            preview
        }
    }
}
"""


def is_scan_running(stash) -> bool:
    """
    Check if a library scan or generate job is currently running.

    Args:
        stash: StashInterface instance

    Returns:
        True if scan/generate job is active
    """
    if not stash:
        return False

    try:
        # Stash Job type has: id, status, subTasks, description, progress, startTime, endTime, addTime
        result = stash.call_GQL("""
            query { jobQueue { status description } }
        """)

        jobs = result.get('jobQueue', []) if result else []

        # Check description for scan-related keywords
        # NOTE: 'auto tag' is intentionally excluded — Auto Tag adds meaningful
        # metadata (performers, studios, tags) that should sync to Plex.
        # 'identify' is excluded too — handled by stash_ids bypass in main().
        scan_keywords = ['scan', 'generate']
        for job in jobs:
            status = (job.get('status') or '').upper()
            description = (job.get('description') or '').lower()
            if status in ('RUNNING', 'READY') and any(kw in description for kw in scan_keywords):
                log_trace(f"Scan job active: {description}")
                return True

    except Exception as e:
        log_trace(f"Could not check job queue: {e}")

    return False


def requires_plex_sync(update_data: dict) -> bool:
    """
    Check if update contains sync-worthy changes.

    Filters out non-metadata updates like play counts, view history,
    and file system only changes.

    Args:
        update_data: Scene update data from Stash hook

    Returns:
        True if update contains metadata fields that should sync to Plex
    """
    # Metadata fields that trigger Plex sync
    sync_fields = [
        'title',
        'details',
        'studio_id',
        'performer_ids',
        'tag_ids',
        'rating100',
        'date',
        'rating',
        'director',
        'studio',
        'performers',
        'tags'
    ]

    # Check if any sync-worthy field is present in the update
    for field in sync_fields:
        if field in update_data:
            return True

    return False


def _parse_timestamp(value) -> Optional[float]:
    """Parse a numeric or ISO-8601 timestamp into a UTC epoch float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            from datetime import datetime, timezone
            if s.endswith('Z'):
                s = s[:-1] + '+00:00'
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def on_scene_update(
    scene_id: int,
    update_data: dict,
    queue_manager: 'QueueManager',
    data_dir: Optional[str] = None,
    sync_timestamps: Optional[dict[int, float]] = None,
    stash=None,
    is_identification: bool = False,
    scan_already_checked: bool = False,
    defer_scene_fetch: bool = False,
    config=None,
) -> bool:
    """
    Handle scene update event with fast enqueue.

    Target: <100ms execution time. Validates metadata before enqueueing
    to ensure clean data enters the queue.

    Args:
        scene_id: Stash scene ID
        update_data: Scene update data from hook
        queue_manager: QueueManager instance (owns dedup + enqueue)
        data_dir: Plugin data directory for sync timestamps
        sync_timestamps: Dict mapping scene_id to last sync timestamp
        stash: StashInterface for fetching scene file path
        is_identification: True if triggered by stash-box identification event
        scan_already_checked: True if caller already verified no scan is running
            (avoids duplicate GraphQL roundtrip)

    Returns:
        True if job was enqueued, False if filtered out or validation failed
    """
    start = time.time()

    try:
        scene_id = int(scene_id)
    except (TypeError, ValueError):
        log_error(f"Invalid scene_id: {scene_id!r}")
        return False

    # Skip if scan/generate job is running (Auto Tag and Identify are NOT
    # blocked — they add meaningful metadata. Only file scans and generate
    # jobs are suppressed to avoid noise from filesystem-only updates.)
    if not scan_already_checked and not is_identification and is_scan_running(stash):
        log_trace(f"Scene {scene_id} skipped - scan job active")
        return False

    # Filter non-sync events before enqueueing. Identification hooks are
    # sync-worthy by themselves: stash_ids means metadata is now available in
    # Stash, and the worker will hydrate the full scene later.
    if not is_identification and not requires_plex_sync(update_data):
        log_trace(f"Scene {scene_id} update filtered (no metadata changes)")
        return False

    # Filter: Timestamp comparison for late update detection
    if sync_timestamps is not None:
        # Try to get updated_at from Stash hook data
        # Fallback to current time if field missing or unparseable
        stash_updated_at = _parse_timestamp(update_data.get('updated_at'))
        if stash_updated_at is None:
            # Stash didn't provide a valid updated_at - use current time as proxy
            # This means we'll re-sync, which is safe (idempotent)
            stash_updated_at = time.time()

        last_synced = sync_timestamps.get(scene_id)
        if last_synced is not None and stash_updated_at <= last_synced:
            log_trace(f"Scene {scene_id} already synced (Stash: {stash_updated_at} <= Last: {last_synced})")
            return False

    # Fast identification path: enqueue only scene id + minimal context.
    # Worker hydrates path/metadata later during queue processing.
    if defer_scene_fetch:
        result = queue_manager.try_enqueue(scene_id, "metadata", {
            'identified': True,
            'updated_at': update_data.get('updated_at'),
        }, dedup_recently_completed=False)
        if not result.enqueued:
            log_info(f"Deferred sync job for scene {scene_id} not enqueued ({result.reason})")
            return False
        elapsed_ms = (time.time() - start) * 1000
        log_debug(f"Enqueued deferred sync job for scene {scene_id} in {elapsed_ms:.1f}ms")
        return True

    # Fetch full scene data from Stash - needed for file path and complete metadata
    file_path = None
    file_paths: list = []
    scene_data = {}
    if stash:
        try:
            # Use raw GraphQL call for complete metadata (stashapi's find_scene uses minimal fragment)
            scene = None
            try:
                if hasattr(stash, 'call_GQL'):
                    result = stash.call_GQL(SCENE_QUERY, {"id": scene_id})
                    scene = result.get("findScene") if result else None
                elif hasattr(stash, '_callGraphQL'):
                    result = stash._callGraphQL(SCENE_QUERY, {"id": scene_id})
                    scene = result.get("findScene") if result else None
                else:
                    scene = stash.find_scene(scene_id)
            except Exception as gql_err:
                log_debug(f"GQL call failed: {gql_err}, falling back to find_scene")
                scene = stash.find_scene(scene_id)

            if scene:
                from validation.scene_extractor import (
                    extract_scene_metadata, get_scene_file_path, get_scene_file_paths,
                )
                file_path = get_scene_file_path(scene) or file_path
                file_paths = get_scene_file_paths(scene)
                scene_data.update(extract_scene_metadata(
                    scene,
                    include_disambiguation=getattr(config, 'performer_disambiguation', False) is True,
                ))

        except Exception as e:
            import traceback
            log_warn(f"Could not fetch scene {scene_id}: {e}")
            traceback.print_exc()

    if not file_path:
        log_error(f"No file path for scene {scene_id}, cannot sync to Plex")
        return False

    # Merge scene_data with update_data (update_data takes precedence)
    # This ensures we have complete metadata even if hook only sent partial update
    merged_data = dict(scene_data)
    merged_data.update(update_data)
    merged_data['path'] = file_path
    merged_data['file_paths'] = file_paths or [file_path]
    update_data = merged_data

    # Don't sync if scene has no meaningful metadata to push — UNLESS this scene
    # has synced successfully before. This prevents a race condition where
    # Scene.Update.Post fires after file scan but before stash-box identification
    # completes — syncing empty metadata would clear existing Plex values on a
    # scene that is still being identified. The post-identification
    # Scene.Update.Post will have the real metadata and sync correctly.
    # A scene present in sync_timestamps has synced before, so it is by
    # definition past the identify race — a deliberate removal (e.g. the last
    # tag deleted) must still reach Plex.
    if not has_meaningful_metadata(update_data) and scene_id not in (sync_timestamps or {}):
        log_debug(f"Scene {scene_id} has no metadata beyond title/path, deferring sync (may still be identifying)")
        return False

    # Build validation data from update_data
    # Title is required - if missing from update, we need to get it
    # For now, if title is missing, we skip validation
    title = update_data.get('title')

    if title and validate_metadata is not None:
        # Build validation dict with available fields
        validation_data = {
            'scene_id': scene_id,
            'title': title,
        }

        # Add optional fields if present
        for field in ['details', 'rating100', 'date', 'studio', 'director', 'performers', 'tags']:
            if field in update_data and update_data[field] is not None:
                validation_data[field] = update_data[field]

        # Validate and sanitize
        validated, error = validate_metadata(validation_data)

        if error:
            # Check if it's a missing title error (critical)
            if 'title' in error.lower() and ('required' in error.lower() or 'empty' in error.lower()):
                log_error(f"Scene {scene_id} validation failed: {error}")
                return False
            # For other validation errors, log warning but continue with sanitized data
            log_warn(f"Scene {scene_id} validation issue: {error}")

        if validated:
            # Use validated/sanitized data for job
            sanitized_data = {
                'title': validated.title,
            }
            # Add optional fields from validated model
            if validated.details is not None:
                sanitized_data['details'] = validated.details
            elif 'details' in update_data:
                sanitized_data['details'] = None
            if validated.rating100 is not None:
                sanitized_data['rating100'] = validated.rating100
            if validated.date is not None:
                sanitized_data['date'] = validated.date

            # studio/performers/tags: a field the update genuinely emptied must
            # still reach the worker as present-and-empty, not be dropped as if
            # the caller never mentioned it (issue #9). SyncMetadata's
            # sanitize_string_list field_validator collapses an emptied list to
            # None by design (it also drops lists that are all-empty-strings
            # after sanitization), so "was emptied" and "was never mentioned"
            # are indistinguishable on validated.performers/validated.tags
            # alone. Fall back to checking presence on update_data (the merged
            # dict actually seen for this update) to recover that distinction,
            # matching the "key absent = preserve, key present-and-empty =
            # clear" contract already implemented in scene_extractor.py.
            if validated.studio is not None:
                sanitized_data['studio'] = validated.studio
            elif 'studio' in update_data:
                sanitized_data['studio'] = None

            if validated.performers is not None:
                sanitized_data['performers'] = validated.performers
            elif 'performers' in update_data:
                sanitized_data['performers'] = []

            if validated.tags is not None:
                sanitized_data['tags'] = validated.tags
            elif 'tags' in update_data:
                sanitized_data['tags'] = []

            if validated.director is not None:
                sanitized_data['director'] = validated.director
            elif 'director' in update_data:
                sanitized_data['director'] = []

            # Preserve any extra fields from original update_data that we don't validate
            for key in ['studio_id', 'performer_ids', 'tag_ids', 'rating', 'path', 'file_paths', 'poster_url', 'background_url']:
                if key in update_data:
                    sanitized_data[key] = update_data[key]

            result = queue_manager.try_enqueue(scene_id, "metadata", sanitized_data)
        else:
            # Validation failed critically (title issues), already logged above
            return False
    else:
        # No title in update or validation not available, enqueue as-is
        # (title might be in Stash already, worker can lookup)
        result = queue_manager.try_enqueue(scene_id, "metadata", update_data)

    if not result.enqueued:
        log_trace(f"Scene {scene_id} already in queue, skipping duplicate ({result.reason})")
        return False

    # Calculate elapsed time and warn if over target
    elapsed_ms = (time.time() - start) * 1000
    log_debug(f"Enqueued sync job for scene {scene_id} in {elapsed_ms:.1f}ms")

    if elapsed_ms > 100:
        log_warn(f"Hook handler exceeded 100ms target ({elapsed_ms:.1f}ms)")

    return True
