"""
Gap detection engine orchestrator for Stash-to-Plex reconciliation.

Integrates GapDetector with infrastructure (Stash GQL, Plex matcher, persistent queue)
to orchestrate end-to-end gap detection: fetch scenes, match against Plex, run detectors,
and enqueue discovered gaps.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
from typing import Any, Optional, TYPE_CHECKING

from validation.scene_extractor import get_scene_file_paths
from reconciliation.detector import GapDetector, GapResult, has_meaningful_metadata

if TYPE_CHECKING:
    from stashapi.stashapp import StashInterface
    from config.config import Stash2PlexConfig

from shared.log import create_logger
_, log_debug, log_info, log_warn, log_error = create_logger("Gap Engine")


# Scene fields reconciliation needs (matches Stash2Plex._BATCH_FRAGMENT plus created_at).
_SCENE_FRAGMENT = """
            id
            title
            details
            date
            director
            created_at
            rating100
            updated_at
            files { path }
            studio { name }
            performers { name disambiguation }
            tags { name }
            paths { screenshot preview }
"""

# Scopes that cover a whole library start from the files in Plex
# (reconciliation.plex_first) instead of from every scene in Stash.
PLEX_FIRST_SCOPES = ("all", "missing_metadata")


def _sort_newest_first(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest-first, so reconciliation prioritizes recently added files.

    Primary key: created_at (date added to Stash). Fallback: metadata date.
    """
    def key(scene: dict[str, Any]) -> tuple[int, str, str]:
        created = scene.get("created_at") or ""
        date_val = scene.get("date") or ""
        scene_id = str(scene.get("id") or "")
        return (1 if created else 0, created, date_val or scene_id)

    return sorted(scenes, key=key, reverse=True)


def _plex_data_from_listing(scenes: list[dict[str, Any]], plex_first) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Plex metadata per scene path, and the matched paths, from the listing.

    When a file is in more than one library, an item with metadata wins,
    so a scene only counts as empty when every copy in Plex is.
    """
    metadata: dict[str, dict[str, Any]] = {}
    matched: set[str] = set()
    for scene in scenes:
        paths = get_scene_file_paths(scene)
        if not paths:
            continue
        path = paths[0]
        # A merged scene has several files; any one of them in Plex counts.
        entries = []
        for candidate in paths:
            entries = plex_first.plex_files.get(candidate) or []
            if entries:
                break
        if not entries:
            continue
        matched.update(paths)
        metadata[path] = next((e.metadata for e in entries if e.metadata), entries[0].metadata)
    return metadata, matched


@dataclass
class GapDetectionResult:
    """Result summary from gap detection run.

    Attributes:
        empty_metadata_count: Number of scenes with empty metadata in Plex
        stale_sync_count: Number of scenes with stale sync timestamps
        missing_count: Number of scenes with no Plex match
        total_gaps: Total number of gaps detected (sum of above)
        enqueued_count: Number of gaps actually enqueued (after dedup)
        skipped_already_queued: Number of gaps skipped (already in queue)
        skipped_no_metadata: Number of gaps skipped due to quality gate (no meaningful metadata)
        scenes_checked: Total number of scenes checked
        errors: List of non-fatal error messages during detection
    """
    empty_metadata_count: int = 0
    stale_sync_count: int = 0
    missing_count: int = 0
    total_gaps: int = 0
    enqueued_count: int = 0
    skipped_already_queued: int = 0
    skipped_no_metadata: int = 0
    scenes_checked: int = 0
    errors: list[str] = field(default_factory=list)


class GapDetectionEngine:
    """Orchestrates gap detection and enqueue operations.

    Connects the pure GapDetector logic to real infrastructure:
    - Stash GQL queries for scene data
    - Plex matcher for file-to-item matching
    - Persistent queue for enqueue operations
    - Match cache for performance optimization

    Args:
        stash: StashInterface instance for GQL queries
        config: Stash2PlexConfig with Plex connection details
        data_dir: Plugin data directory (for sync_timestamps.json, queue, cache)
        queue: Optional SQLiteAckQueue (if provided, gaps are enqueued; if None, detection-only)
    """

    def __init__(
        self,
        stash: "StashInterface",
        config: "Stash2PlexConfig",
        data_dir: str,
        queue_manager=None
    ):
        self.stash = stash
        self.config = config
        self.data_dir = data_dir
        self.queue_manager = queue_manager
        self.detector = GapDetector()

    def run(self, scope: str = "all") -> GapDetectionResult:
        """Run gap detection and optionally enqueue discovered gaps.

        Args:
            scope: Scope of scenes to check:
                - "all": All scenes in library
                - "recent": Scenes added in last 24 hours (by created_at)
                - "recent_7days": Scenes added in last 7 days (by created_at)
                - "missing_metadata": Empty-metadata gaps only (all scenes)

        Returns:
            GapDetectionResult with counts and any errors encountered

        Execution steps:
            1. Fetch Stash scenes via GQL (with scope filtering)
            2. Load sync_timestamps from disk
            3. Build Plex item metadata dict for empty detection
            4. Build matched_paths set for missing detection (lighter pre-check)
            5. Run three detection methods
            6. Enqueue gaps (if queue provided), with deduplication
            7. Return summary
        """
        result = GapDetectionResult()

        # Step 1: Fetch the scenes to check. Whole-library scopes start from
        # the files in Plex; the date-limited scopes from Stash's recent scenes.
        plex_first = None
        unmatched_only = False
        try:
            if scope in PLEX_FIRST_SCOPES:
                unmatched_only = scope == "missing_metadata" and os.getenv(
                    "STASH2PLEX_RECONCILE_USE_PLEX_UNMATCHED", "1").lower() not in ("0", "false", "no")
                plex_first = self._collect_plex_first(unmatched_only)
                scenes = _sort_newest_first(plex_first.scenes)
            else:
                scenes = self._fetch_stash_scenes(scope)

            if scope == "missing_metadata":
                # Optional cap (0 disables cap).
                cap = int(os.getenv("STASH2PLEX_RECONCILE_MAX_SCENES", "0") or "0")
                if cap > 0 and len(scenes) > cap:
                    log_info(f"Scope 'missing_metadata': limiting to newest {cap} scenes (of {len(scenes)})")
                    scenes = scenes[:cap]

            result.scenes_checked = len(scenes)
            if not scenes:
                log_info("No scenes found to check")
                return result
            log_info(f"Checking {len(scenes)} scenes for gaps")
        except Exception as e:
            result.errors.append(f"Failed to fetch scenes: {e}")
            log_error(f"Failed to fetch scenes: {e}")
            return result

        # Step 2: Load sync timestamps
        from sync_queue.operations import load_sync_timestamps
        sync_timestamps = load_sync_timestamps(self.data_dir)
        log_debug(f"Loaded {len(sync_timestamps)} sync timestamps")

        plex_items_metadata: dict[str, dict[str, Any]] = {}

        # Special path: missing_metadata mode is driven directly by Plex's
        # unmatched list (source of truth), not matcher/cache confidence.
        if scope == "missing_metadata" and unmatched_only:
            # Build gap list directly from the unmatched candidate set
            # that have meaningful Stash metadata to push.
            empty_gaps = []
            for scene in scenes:
                if not has_meaningful_metadata(scene):
                    continue
                try:
                    sid = int(scene.get('id'))
                except (TypeError, ValueError):
                    continue
                empty_gaps.append(GapResult(
                    scene_id=sid,
                    gap_type='empty_metadata',
                    scene_data=scene,
                    reason='Plex reports item as unmatched; Stash has meaningful metadata',
                ))

            stale_gaps = []
            missing_gaps = []
        elif scope == "missing_metadata":
            # Plex's unmatched filter turned off: judge emptiness from the
            # metadata in the listing instead.
            plex_items_metadata, _ = _plex_data_from_listing(scenes, plex_first)
            empty_gaps = self.detector.detect_empty_metadata(scenes, plex_items_metadata)
            stale_gaps = []
            missing_gaps = []
        elif plex_first is not None:
            # Every scene here is in Plex, and the listing already carries
            # each item's metadata: no per-scene Plex lookups needed.
            plex_items_metadata, matched_paths = _plex_data_from_listing(scenes, plex_first)
            empty_gaps = self.detector.detect_empty_metadata(scenes, plex_items_metadata)
            stale_gaps = self.detector.detect_stale_syncs(scenes, sync_timestamps)
            missing_gaps = []
            if getattr(self.config, 'reconcile_missing', True):
                log_info("Starting from Plex's files, so scenes missing from Plex aren't looked for; "
                         "Reconcile Library (Recent) and (Last 7 Days) still do")
        else:
            # Step 3 & 4: Build Plex metadata and matched paths
            try:
                plex_items_metadata, matched_paths = self._build_plex_data(scenes, sync_timestamps)
                log_debug(f"Built metadata for {len(plex_items_metadata)} Plex items, {len(matched_paths)} matched paths")
            except Exception as e:
                # PlexServerDown or other critical errors
                result.errors.append(f"Failed to build Plex data: {e}")
                log_error(f"Failed to build Plex data: {e}")
                return result

            # Step 5: Run detectors
            empty_gaps = self.detector.detect_empty_metadata(scenes, plex_items_metadata)
            stale_gaps = self.detector.detect_stale_syncs(scenes, sync_timestamps)
            if getattr(self.config, 'reconcile_missing', True):
                missing_gaps = self.detector.detect_missing(scenes, sync_timestamps, matched_paths)
            else:
                missing_gaps = []
                log_debug("Skipping 'missing from Plex' detection (reconcile_missing=false)")

        result.empty_metadata_count = len(empty_gaps)
        result.stale_sync_count = len(stale_gaps)
        result.missing_count = len(missing_gaps)
        result.total_gaps = result.empty_metadata_count + result.stale_sync_count + result.missing_count

        if scope == "missing_metadata":
            self._log_missing_metadata_diagnostics(scenes, plex_items_metadata, empty_gaps)

        log_info(f"Gaps detected: {result.empty_metadata_count} empty metadata, "
                 f"{result.stale_sync_count} stale, {result.missing_count} missing")

        # Step 6: Enqueue gaps (if queue_manager provided)
        if self.queue_manager is not None:
            try:
                enqueued, skipped, skipped_no_metadata = self._enqueue_gaps(empty_gaps, stale_gaps, missing_gaps)
                result.enqueued_count = enqueued
                result.skipped_already_queued = skipped
                result.skipped_no_metadata = skipped_no_metadata
                msg = f"Enqueued {enqueued} gaps ({skipped} already queued)"
                if skipped_no_metadata > 0:
                    msg += f", {skipped_no_metadata} skipped (no Stash metadata yet — add studio/performers/tags/date to sync)"
                log_info(msg)
            except Exception as e:
                result.errors.append(f"Failed to enqueue gaps: {e}")
                log_error(f"Failed to enqueue gaps: {e}")
        else:
            log_info("Detection-only mode (no queue provided)")

        return result

    def _fetch_stash_scenes(self, scope: str) -> list[dict[str, Any]]:
        """Fetch the scenes added to Stash recently, newest first.

        Args:
            scope: "recent" (added in the last 24 hours) or "recent_7days".
                The whole-library scopes start from Plex instead
                (see _collect_plex_first).

        Returns:
            List of scene dicts with all needed fields
        """
        days = {"recent": 1, "recent_7days": 7}.get(scope)
        if days is None:
            raise ValueError(f"Scope {scope!r} is not fetched from Stash")
        # By date added (created_at), not metadata update date
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        log_debug(f"Fetching scenes added since {since}")
        scenes = self.stash.find_scenes(
            f={"created_at": {"value": since, "modifier": "GREATER_THAN"}},
            fragment=_SCENE_FRAGMENT
        )
        return _sort_newest_first(scenes or [])

    def _connect_to_plex(self):
        """Connect to Plex server with error translation.

        Returns:
            Connected PlexServer instance.

        Raises:
            PlexServerDown: If Plex server is unreachable.
        """
        from plex.client import PlexClient
        from plex.exceptions import PlexServerDown, translate_plex_exception

        try:
            client = PlexClient(
                url=self.config.plex_url,
                token=self.config.plex_token
            )
            plex = client.server
            log_debug(f"Connected to Plex server: {plex.friendlyName}")
            return plex
        except Exception as e:
            translated = translate_plex_exception(e)
            if isinstance(translated, PlexServerDown):
                log_error("Plex server is down, aborting gap detection")
                raise PlexServerDown("Plex server unreachable") from e
            raise

    def _init_caches(self):
        """Initialize library and match caches.

        Returns:
            Tuple of (library_cache, match_cache), either may be None on failure.
        """
        from plex.cache import PlexCache, MatchCache

        try:
            return PlexCache(self.data_dir), MatchCache(self.data_dir)
        except Exception as e:
            log_warn(f"Failed to initialize caches, continuing without: {e}")
            return None, None

    def _get_library_sections(self, plex) -> dict[str, Any]:
        """Resolve configured library names to Plex LibrarySection objects.

        Args:
            plex: Connected PlexServer instance.

        Returns:
            Dict of library_name -> LibrarySection.

        Raises:
            Exception: If no libraries could be resolved.
        """
        # plex_libraries is a @property that returns list[str] (empty if plex_library is None)
        libraries = self.config.plex_libraries
        sections = {}
        for lib_name in libraries:
            try:
                sections[lib_name] = plex.library.section(lib_name)
            except Exception as e:
                log_warn(f"Failed to get library '{lib_name}': {e}")

        if not sections:
            raise Exception("No Plex libraries available")
        return sections

    def _collect_plex_first(self, unmatched_only: bool):
        """Stash scenes for the files in the configured Plex libraries.

        Raises on a Plex or Stash error; run() records it and stops.
        """
        from reconciliation.plex_first import collect

        return collect(self.config, self.stash, _SCENE_FRAGMENT, unmatched_only=unmatched_only)

    def _build_plex_data(
        self,
        scenes: list[dict[str, Any]],
        sync_timestamps: dict[int, float]
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Build Plex metadata dict and matched_paths set.

        Orchestrates: connect to Plex, init caches, resolve libraries,
        then process scenes in batches for memory efficiency.

        Args:
            scenes: Stash scenes to check
            sync_timestamps: Scene ID to timestamp mapping

        Returns:
            Tuple of (plex_items_metadata dict, matched_paths set)

        Raises:
            PlexServerDown: If Plex server is unreachable.
        """
        plex_items_metadata = {}
        matched_paths = set()

        plex = self._connect_to_plex()
        library_cache, match_cache = self._init_caches()
        library_sections = self._get_library_sections(plex)

        # Use configurable batch size (default 100 if not set or invalid)
        try:
            batch_size = int(self.config.reconcile_batch_size)
        except (AttributeError, ValueError, TypeError):
            batch_size = 100

        for i in range(0, len(scenes), batch_size):
            batch = scenes[i:i + batch_size]
            self._process_scene_batch(
                batch,
                sync_timestamps,
                library_sections,
                library_cache,
                match_cache,
                plex_items_metadata,
                matched_paths
            )

            if (i + batch_size) % 50 == 0 or (i + batch_size) >= len(scenes):
                log_debug(f"Processed {min(i + batch_size, len(scenes))}/{len(scenes)} scenes")

        return plex_items_metadata, matched_paths

    def _process_scene_batch(
        self,
        scenes: list[dict[str, Any]],
        sync_timestamps: dict[int, float],
        library_sections: dict[str, Any],
        library_cache: Optional[Any],
        match_cache: Optional[Any],
        plex_items_metadata: dict[str, dict[str, Any]],
        matched_paths: set[str]
    ):
        """Process a batch of scenes to build Plex metadata and matched paths.

        This implements the lighter pre-check strategy:
        1. If scene in sync_timestamps, mark as matched (skip matcher)
        2. If scene NOT in sync_timestamps, try matcher

        Args:
            scenes: Batch of scenes to process
            sync_timestamps: Scene ID to timestamp mapping
            library_sections: Dict of library name to section object
            library_cache: Optional PlexCache instance
            match_cache: Optional MatchCache instance
            plex_items_metadata: Output dict to populate with Plex metadata
            matched_paths: Output set to populate with matched file paths
        """
        from plex.matcher import (
            find_plex_items_with_confidence, MatchConfidence, expected_plex_paths, item_matches_path,
        )
        from plex.exceptions import PlexNotFound
        from shared_lib.prefix_path_map import parse_prefix_mappings

        raw_path_map = getattr(self.config, 'plex_unmatched_path_map', None)
        path_mappings = parse_prefix_mappings(raw_path_map if isinstance(raw_path_map, str) else None)
        full_path_matching = getattr(self.config, 'full_path_matching', True) is not False

        for scene in scenes:
            scene_id = scene.get('id')
            scene_paths = get_scene_file_paths(scene)
            if not scene_paths:
                continue

            file_path = scene_paths[0]

            try:
                scene_id_int = int(scene_id)
            except (TypeError, ValueError):
                continue

            # If scene has sync timestamp, it's already matched to a Plex item.
            # Skip expensive Plex matcher when scene is already up-to-date
            # (updated_at <= sync_timestamps[scene_id_int]).
            if scene_id_int in sync_timestamps:
                matched_paths.update(scene_paths)
                updated_at_str = scene.get('updated_at')
                if updated_at_str:
                    try:
                        normalized = updated_at_str.replace('Z', '+00:00')
                        dt = datetime.fromisoformat(normalized)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if dt.timestamp() <= sync_timestamps[scene_id_int]:
                            continue
                    except (ValueError, AttributeError):
                        pass

            # Scene not in sync_timestamps - try matcher. Like the sync worker,
            # look in every library and prefer the file at the exact path: one
            # library may hold only a same-named file from another folder.
            plex_item = None
            for candidate_path in scene_paths:
                exact_item = None
                expected = expected_plex_paths(candidate_path, path_mappings) if full_path_matching else None
                for lib_name, library in library_sections.items():
                    try:
                        confidence, item, candidates = find_plex_items_with_confidence(
                            library,
                            candidate_path,
                            library_cache=library_cache,
                            match_cache=match_cache,
                            debug_logging=self.config.debug_logging if hasattr(self.config, 'debug_logging') else False,
                            path_mappings=path_mappings,
                            full_path_matching=full_path_matching,
                        )
                    except PlexNotFound:
                        # Expected for missing items - not an error
                        continue
                    except Exception as e:
                        # Non-fatal matcher errors - log and continue
                        log_debug(f"Matcher error for scene {scene_id}: {e}")
                        continue
                    if expected is not None:
                        exact_item = next((c for c in candidates if item_matches_path(c, expected)), None)
                        if exact_item is not None:
                            break
                    if plex_item is None and confidence == MatchConfidence.HIGH and item is not None:
                        plex_item = item
                        if expected is None:
                            break
                if exact_item is not None:
                    plex_item = exact_item
                if plex_item is not None:
                    break
            if plex_item is not None:
                matched_paths.update(scene_paths)

            # Extract metadata if we found a match
            if plex_item is not None:
                try:
                    metadata = self._extract_plex_metadata(plex_item)
                    plex_items_metadata[file_path] = metadata
                except Exception as e:
                    log_debug(f"Failed to extract metadata for {file_path}: {e}")

    def _extract_plex_metadata(self, plex_item: Any) -> dict[str, Any]:
        """Extract metadata from a Plex item for gap detection.

        Converts Plex's data format to the shape used by has_meaningful_metadata:
        - studio: studio name string or None
        - performers: list of actor names
        - tags: list of genre names
        - details: summary text
        - date: year or originallyAvailableAt
        - rating100: userRating on 0-100 scale

        Note: rating100 is extracted for completeness but NOT used by
        has_meaningful_metadata() quality gate (see detector.py for rationale).

        Args:
            plex_item: plexapi Video object

        Returns:
            Dict with metadata fields (may be empty/None)
        """
        metadata = {}

        # Studio
        studio = getattr(plex_item, 'studio', None)
        if studio:
            metadata['studio'] = studio

        # Performers (Plex calls them 'actors')
        actors = getattr(plex_item, 'actors', None) or []
        if actors:
            metadata['performers'] = [a.tag for a in actors if hasattr(a, 'tag')]

        # Tags (Plex calls them 'genres')
        genres = getattr(plex_item, 'genres', None) or []
        if genres:
            metadata['tags'] = [g.tag for g in genres if hasattr(g, 'tag')]

        # Details (Plex calls it 'summary')
        summary = getattr(plex_item, 'summary', None)
        if summary:
            metadata['details'] = summary

        # Date (try year first, then originallyAvailableAt)
        year = getattr(plex_item, 'year', None)
        if year:
            metadata['date'] = str(year)
        else:
            orig_date = getattr(plex_item, 'originallyAvailableAt', None)
            if orig_date:
                metadata['date'] = str(orig_date)

        # Rating (Plex userRating is 0.0-10.0, convert to 0-100)
        user_rating = getattr(plex_item, 'userRating', None)
        if user_rating is not None:
            try:
                metadata['rating100'] = int(float(user_rating) * 10)
            except (ValueError, TypeError):
                # Skip if userRating is not a valid number
                pass

        return metadata

    def _log_missing_metadata_diagnostics(
        self,
        scenes: list[dict[str, Any]],
        plex_items_metadata: dict[str, dict[str, Any]],
        empty_gaps: list,
    ) -> None:
        """Emit evidence for why scenes were/weren't classified as empty metadata gaps."""
        try:
            gap_ids = {g.scene_id for g in empty_gaps}
            stats = {
                'total_scenes': len(scenes),
                'with_plex_match': 0,
                'stash_has_meaningful': 0,
                'plex_has_core_fields': 0,
                'classified_empty_gap': len(empty_gaps),
            }
            examples = []

            for scene in scenes:
                scene_paths = get_scene_file_paths(scene)
                if not scene_paths:
                    continue
                file_path = scene_paths[0]

                plex_meta = plex_items_metadata.get(file_path)
                if not plex_meta:
                    continue

                stats['with_plex_match'] += 1
                stash_meaningful = has_meaningful_metadata(scene)
                if stash_meaningful:
                    stats['stash_has_meaningful'] += 1

                plex_has_core = any([
                    bool(plex_meta.get('studio')),
                    bool(plex_meta.get('performers')),
                    bool(plex_meta.get('tags')),
                    bool(plex_meta.get('details')),
                ])
                if plex_has_core:
                    stats['plex_has_core_fields'] += 1

                try:
                    sid = int(scene.get('id'))
                except Exception:
                    sid = None

                if len(examples) < 20:
                    examples.append({
                        'scene_id': sid,
                        'in_empty_gap': bool(sid in gap_ids) if sid is not None else False,
                        'stash_meaningful': stash_meaningful,
                        'plex_flags': {
                            'studio': bool(plex_meta.get('studio')),
                            'performers': bool(plex_meta.get('performers')),
                            'tags': bool(plex_meta.get('tags')),
                            'details': bool(plex_meta.get('details')),
                            'date': bool(plex_meta.get('date')),
                        },
                    })

            log_info(f"Missing-metadata diagnostics: {stats}")
            for ex in examples:
                log_info(f"Missing-metadata sample: {ex}")
        except Exception as e:
            log_warn(f"Missing-metadata diagnostics failed: {e}")

    def _enqueue_gaps(
        self,
        empty_gaps: list,
        stale_gaps: list,
        missing_gaps: list
    ) -> tuple[int, int, int]:
        """Enqueue discovered gaps as sync jobs.

        Deduplicates:
        - Against scenes already in queue (via get_queued_scene_ids)
        - Against scenes already synced (via sync_timestamps — persistent guard not
          bounded by queue row age, preventing re-enqueue after 24h+ sessions)
        - Across gap types (same scene may appear in multiple lists)

        Args:
            empty_gaps: List of GapResult from detect_empty_metadata
            stale_gaps: List of GapResult from detect_stale_syncs
            missing_gaps: List of GapResult from detect_missing

        Returns:
            Tuple of (enqueued_count, skipped_already_queued, skipped_no_metadata)
        """
        from sync_queue.operations import load_sync_timestamps
        from datetime import datetime

        # Load sync timestamps for persistent already-synced guard.
        # This is the primary defence against infinite requeue: if a scene has a
        # sync_timestamp >= its Stash updated_at, it was already synced with current
        # data and must not be re-enqueued regardless of how old its queue row is.
        sync_timestamps = load_sync_timestamps(self.data_dir)

        enqueued_count = 0
        skipped_count = 0
        skipped_no_metadata_count = 0
        seen_scene_ids: set[int] = set()

        # Combine all gaps
        all_gaps = list(empty_gaps) + list(stale_gaps) + list(missing_gaps)

        for gap in all_gaps:
            scene_id = gap.scene_id
            scene_data = gap.scene_data

            # Dedup within this reconciliation run independent of queue state.
            # A background worker may drain a just-enqueued row before this loop
            # sees the same scene through another gap type.
            if scene_id in seen_scene_ids:
                skipped_count += 1
                continue
            seen_scene_ids.add(scene_id)

            # Persistent already-synced guard: skip if sync_timestamp >= updated_at.
            # This prevents re-enqueue of scenes processed in sessions older than the
            # queue completed_window — the root cause of the infinite requeue loop.
            # detect_stale_syncs and detect_missing already filter by sync_timestamps
            # before producing gaps, but detect_empty_metadata does not — it re-detects
            # based on current Plex state, which may be empty due to Plex processing lag.
            if scene_id in sync_timestamps:
                updated_at_str = scene_data.get('updated_at')
                if updated_at_str:
                    try:
                        updated_at_epoch = datetime.fromisoformat(
                            updated_at_str.replace('Z', '+00:00')
                        ).timestamp()
                        if sync_timestamps[scene_id] >= updated_at_epoch:
                            log_debug(
                                f"Scene {scene_id} already synced (sync={sync_timestamps[scene_id]:.0f} "
                                f">= updated_at={updated_at_epoch:.0f}), skipping re-enqueue"
                            )
                            skipped_count += 1
                            continue
                    except (ValueError, AttributeError):
                        pass  # Can't parse updated_at — allow enqueue as safe fallback

            # Build job data
            job_data = self._build_job_data(scene_data)
            if job_data is None:
                # Scene has no files, skip
                skipped_count += 1
                continue

            # Quality gate: don't enqueue scenes with no meaningful metadata —
            # UNLESS this scene has synced successfully before. Same guard as
            # hooks/handlers.py: it exists to stop a stash-box identification
            # race from wiping Plex values on a scene that is still being
            # identified. A scene_id already present in sync_timestamps has
            # synced before, so it is by definition past that race — a
            # deliberate removal (e.g. the last tag deleted) must still be
            # enqueued so Plex learns about it.
            if not has_meaningful_metadata(job_data) and scene_id not in sync_timestamps:
                log_debug(f"Scene {scene_id} has no meaningful metadata, skipping enqueue")
                skipped_no_metadata_count += 1
                continue

            # Enqueue via queue_manager. Reconciliation has already proven the
            # gap still exists, so completed queue history must not block a new
            # attempt. Pending/in-progress rows still block duplicates.
            result = self.queue_manager.try_enqueue(
                scene_id,
                "metadata",
                job_data,
                dedup_recently_completed=False,
            )
            if result.enqueued:
                enqueued_count += 1
            else:
                skipped_count += 1

        return enqueued_count, skipped_count, skipped_no_metadata_count

    def _build_job_data(self, scene: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Build job data dict from Stash scene.

        Args:
            scene: Stash scene dict from GQL

        Returns:
            Job data dict, or None if scene has no files
        """
        from validation.scene_extractor import extract_scene_metadata, get_scene_file_paths

        file_paths = get_scene_file_paths(scene)
        if not file_paths:
            return None

        job_data = extract_scene_metadata(
            scene,
            include_disambiguation=getattr(self.config, 'performer_disambiguation', False) is True,
        )
        job_data['path'] = file_paths[0]
        job_data['file_paths'] = file_paths
        return job_data
