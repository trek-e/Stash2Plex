"""
Plex item matching logic with optional caching support.

Fast path: title search derived from filename, then verify by filename match.
Slow fallback: scan all items if title search fails.

Caching support (optional):
- library_cache: PlexCache for library items and search results
- match_cache: MatchCache for path-to-item key mappings

When caches are provided:
1. Check match_cache for existing path-to-key mapping
2. If hit, fetch item directly via library.fetchItem(key) (1 API call vs search)
3. If miss or stale, fall back to search/all logic
4. After successful match, store in match_cache

Cache stores simplified dicts, but matching returns actual plexapi Video objects.
"""

from enum import Enum
import re
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from plexapi.library import LibrarySection
    from plexapi.video import Video
    from plex.cache import PlexCache, MatchCache

from shared.log import create_logger
_, log_debug, log_info, log_warn, _ = create_logger("Matcher")


def _cached_item_has_file(item_data: dict, filename: str, case_insensitive: bool = True) -> bool:
    """
    Check if cached item data has a file matching the given filename.

    Args:
        item_data: Dict with 'file_paths' list from cache
        filename: Filename to match (not full path)
        case_insensitive: If True, compare case-insensitively

    Returns:
        True if item has matching filename
    """
    file_paths = item_data.get('file_paths', [])
    compare_name = filename.lower() if case_insensitive else filename

    for file_path in file_paths:
        cached_name = Path(file_path).name
        if case_insensitive:
            cached_name = cached_name.lower()
        if cached_name == compare_name:
            return True
    return False


def _item_has_file(item, path_or_filename: str, exact: bool = True, case_insensitive: bool = False) -> bool:
    """
    Check if a Plex item has a media file matching the given path or filename.

    Args:
        item: Plex video item
        path_or_filename: Full path or just filename to match
        exact: If True, match full path; if False, match filename only
        case_insensitive: If True, compare case-insensitively

    Returns:
        True if item has matching file
    """
    try:
        if not hasattr(item, 'media') or not item.media:
            return False

        compare_val = path_or_filename.lower() if case_insensitive else path_or_filename

        for media in item.media:
            if not hasattr(media, 'parts') or not media.parts:
                continue
            for part in media.parts:
                if not hasattr(part, 'file') or not part.file:
                    continue

                file_path = part.file
                if case_insensitive:
                    file_path = file_path.lower()

                if exact:
                    if file_path == compare_val:
                        return True
                else:
                    # Match filename only
                    if file_path.endswith('/' + compare_val) or file_path.endswith('\\' + compare_val):
                        return True
                    # Also check without path separator for edge cases
                    if Path(file_path).name == (Path(path_or_filename).name if not case_insensitive else Path(path_or_filename).name.lower()):
                        return True
    except Exception as e:
        log_debug(f"Error checking item files: {e}")

    return False


def _is_windows_path(path: str) -> bool:
    """A drive-letter (C:/...) or network-share (//server/...) path, either slash."""
    p = path.replace('\\', '/')
    return p.startswith('//') or (len(p) >= 2 and p[0].isalpha() and p[1] == ':')


def _normalize_path(path: str) -> str:
    """Normalize a path for comparison: forward slashes, doubled slashes
    collapsed, and case-folded when it is a Windows path.

    Windows ignores case in paths; Linux doesn't, so two Linux paths must
    match exactly (see ExpectedPaths for comparing across the two).
    """
    path = path.replace('\\', '/')
    # Collapse doubled slashes, keeping a UNC path's leading pair.
    lead = '//' if path.startswith('//') else ''
    normalized = lead + re.sub(r'/{2,}', '/', path[len(lead):])
    return normalized.casefold() if _is_windows_path(normalized) else normalized


class ExpectedPaths:
    """The normalized Plex-side paths a Stash file could have.

    `in` takes a normalized Plex path. It matches ignoring case when either
    side is a Windows path (Plex or Stash on Windows), exactly when both are
    Linux paths.
    """

    def __init__(self, paths, any_case: bool = False):
        self._paths = set(paths)
        self._folded = {p.casefold() for p in self._paths}
        self.any_case = any_case or any(_is_windows_path(p) for p in self._paths)

    def __contains__(self, path) -> bool:
        if path in self._paths:
            return True
        return (self.any_case or _is_windows_path(path)) and path.casefold() in self._folded

    def __iter__(self):
        return iter(self._paths)

    def __len__(self) -> int:
        return len(self._paths)

    def __eq__(self, other) -> bool:
        return set(self._paths) == set(other)

    def __repr__(self) -> str:
        return f"ExpectedPaths({sorted(self._paths)!r}, any_case={self.any_case})"


def _first_segment(normalized_path: str) -> str:
    """The first component of a normalized path: 'data' for '/data/x', 'c:' for 'c:/x'."""
    return normalized_path.lstrip('/').split('/', 1)[0]


def _item_paths(item) -> list:
    """Every media part path of a Plex item."""
    paths = []
    try:
        for media in getattr(item, 'media', None) or []:
            for part in getattr(media, 'parts', None) or []:
                file_path = getattr(part, 'file', None)
                if isinstance(file_path, str) and file_path:
                    paths.append(file_path)
    except Exception as e:
        log_debug(f"Error reading item paths: {e}")
    return paths


def paths_comparable(plex_paths, expected_paths: set) -> bool:
    """True if Plex's paths live in the same tree as the expected ones.

    When Plex and Stash see files under different roots (say Stash '/data',
    Plex '/media') and no path map says how they relate, a full-path check
    can't succeed and isn't attempted. When they share a root, a Plex file
    with the right name in another folder is a different file.
    """
    roots = {_first_segment(p) for p in expected_paths}
    folded_roots = {r.casefold() for r in roots}
    any_case = getattr(expected_paths, 'any_case', False)
    for p in plex_paths:
        normalized = _normalize_path(p)
        segment = _first_segment(normalized)
        if segment in roots:
            return True
        if (any_case or _is_windows_path(normalized)) and segment.casefold() in folded_roots:
            return True
    return False


def suggest_path_map(stash_path: str, plex_path: str) -> Optional[str]:
    """A plex_unmatched_path_map rule that would turn stash_path into plex_path.

    The two paths must end in the same file name and at least one folder,
    compared case-insensitively; what comes before that shared tail is the
    Plex and Stash prefix. When that would leave Stash's prefix empty (Stash
    '/media2/...', Plex '/mnt/media2/...'), the top shared folder goes in the
    prefixes instead, since a path map can't map the root; likewise for Plex
    (Plex '/media/...', Stash '/data/media/...'). Returns None when
    they share too little to tell where the mounts differ, or when they are
    already the same path.
    """
    stash_parts = stash_path.replace('\\', '/').rstrip('/').split('/')
    plex_parts = plex_path.replace('\\', '/').rstrip('/').split('/')
    shared = 0
    while (shared < min(len(stash_parts), len(plex_parts))
           and stash_parts[-1 - shared].casefold() == plex_parts[-1 - shared].casefold()):
        shared += 1
    # Leave at least one folder (or drive) of each path for its prefix: a
    # rule can't map the root, and parse_prefix_mappings drops one that tries.
    while shared > 0 and (not any(stash_parts[:-shared]) or not any(plex_parts[:-shared])):
        shared -= 1
    # The file name plus at least one folder must still be shared.
    if shared < 2:
        return None
    stash_prefix = '/'.join(stash_parts[:-shared])
    plex_prefix = '/'.join(plex_parts[:-shared])
    if not stash_prefix or not plex_prefix or stash_prefix.casefold() == plex_prefix.casefold():
        return None
    return f"{plex_prefix}=>{stash_prefix}"


# Path map hints already logged by this process, so each is logged once,
# and only the first few: one is usually enough to show what is wrong.
_path_map_hints: set = set()
_MAX_PATH_MAP_HINTS = 3


def _hint_path_map(stash_path: str, plex_paths: list) -> None:
    """Say once how to let full-path matching compare Stash and Plex paths."""
    from validation.obfuscation import obfuscate_path
    rules = [r for r in (suggest_path_map(stash_path, p) for p in plex_paths) if r]
    # The rule from the Plex path sharing the longest tail is the likeliest.
    rule = min(rules, key=len) if rules else None
    key = rule or _first_segment(_normalize_path(stash_path))
    if key in _path_map_hints or len(_path_map_hints) >= _MAX_PATH_MAP_HINTS:
        return
    _path_map_hints.add(key)
    if rule:
        plex_prefix, stash_prefix = rule.split('=>', 1)
        log_info(
            f"Full-path matching can't compare paths: Stash has this file under "
            f"'{obfuscate_path(stash_prefix)}', Plex under '{obfuscate_path(plex_prefix)}'. "
            f"Add '{obfuscate_path(plex_prefix)}=>{obfuscate_path(stash_prefix)}' to the Plex "
            f"Path Map setting (plex_unmatched_path_map) so same-named files in different "
            f"folders are told apart. Matching by file name until then."
        )
    else:
        root = '/' + stash_path.replace('\\', '/').lstrip('/').split('/', 1)[0]
        log_info(
            f"Full-path matching can't compare paths: Stash's start with "
            f"'{obfuscate_path(root)}' and no Plex path does. If Plex "
            f"mounts your media somewhere else, set the Plex Path Map setting "
            f"(plex_unmatched_path_map), e.g. '/plex/prefix=>/stash/prefix'. "
            f"Matching by file name until then."
        )


def expected_plex_paths(stash_path: str, path_mappings: Optional[list] = None) -> set:
    """Normalized Plex-side paths that a Stash file could have.

    Args:
        stash_path: File path as Stash reports it
        path_mappings: (plex_prefix, stash_prefix) pairs from
            ``shared_lib.prefix_path_map.parse_prefix_mappings``

    Returns:
        Set of normalized paths: the Stash path itself plus every translation
        through a matching mapping.
    """
    from shared_lib.prefix_path_map import stash_to_plex_candidates
    return ExpectedPaths(
        {_normalize_path(p) for p in stash_to_plex_candidates(stash_path, path_mappings or [])},
        any_case=_is_windows_path(stash_path),
    )


def item_matches_path(item, expected_paths: set) -> bool:
    """True if any media part of a Plex item has one of the expected full paths."""
    return any(_normalize_path(p) in expected_paths for p in _item_paths(item))


def _scan_library_for_paths(library, library_name, expected_paths, library_cache, debug_logging):
    """Every item in a library with one of the expected full paths.

    Uses the library cache when it has the library: cached file paths are
    checked first, so only exact items are fetched from Plex.
    """
    found = []
    try:
        cached_items = library_cache.get_library_items(library_name) if library_cache is not None else None
        if cached_items is not None:
            for item_data in cached_items:
                if any(_normalize_path(p) in expected_paths for p in item_data.get('file_paths', [])):
                    try:
                        actual_item = library.fetchItem(item_data['key'])
                        if actual_item is not None:
                            found.append(actual_item)
                    except Exception as e:
                        log_debug(f"Failed to fetch cached item {item_data['key']}: {e}")
        else:
            all_items = library.all()
            if library_cache is not None:
                library_cache.set_library_items(library_name, all_items)
            found = [item for item in all_items if item_matches_path(item, expected_paths)]
        if debug_logging:
            log_info(f"[DEBUG] Exact-path scan of '{library_name}' found {len(found)} item(s)")
    except Exception as e:
        log_warn(f"Exact-path scan failed: {e}")
    return found


def _scan_library_by_filename(library, library_name, filename_lower, library_cache, debug_logging):
    """Scan every item in a library for a matching filename (uses library_cache when given)."""
    found = []
    try:
        if debug_logging:
            log_info("[DEBUG] Scanning all library items by filename")
        else:
            log_debug("Fallback: scanning all items...")

        cached_items = None
        if library_cache is not None:
            cached_items = library_cache.get_library_items(library_name)

        if cached_items is not None:
            # Cache hit - match against cached data, then fetch actual items
            log_debug(f"Library cache hit: {len(cached_items)} items")
            for item_data in cached_items:
                if _cached_item_has_file(item_data, filename_lower, case_insensitive=True):
                    try:
                        actual_item = library.fetchItem(item_data['key'])
                        if actual_item is not None:
                            found.append(actual_item)
                            log_info(f"Found (cached): {actual_item.title}")
                    except Exception as e:
                        log_debug(f"Failed to fetch cached item {item_data['key']}: {e}")
        else:
            # Cache miss - do actual library scan
            all_items = library.all()
            log_debug(f"Scanning {len(all_items)} items...")
            if library_cache is not None:
                library_cache.set_library_items(library_name, all_items)
            for item in all_items:
                if _item_has_file(item, filename_lower, exact=False, case_insensitive=True):
                    found.append(item)
                    log_info(f"Found: {item.title}")
    except Exception as e:
        log_warn(f"Scan failed: {e}")
    return found


class MatchConfidence(Enum):
    HIGH = "high"   # Single unique match - auto-sync safe
    LOW = "low"     # Multiple candidates - needs review


def find_plex_item_by_path(
    library: "LibrarySection",
    stash_path: str,
    plex_path_prefix: Optional[str] = None,
    stash_path_prefix: Optional[str] = None,
) -> Optional["Video"]:
    """
    Find Plex item matching a Stash file path.

    NOTE: This function is unused in production code. All callers use
    find_plex_items_with_confidence() instead. Kept for backward compatibility.

    Fast path: title search then verify filename.
    Slow fallback: scan all items by filename if title search fails.

    Args:
        library: Plex library section to search
        stash_path: File path from Stash
        plex_path_prefix: Reserved for future use (path translation not implemented)
        stash_path_prefix: Reserved for future use (path translation not implemented)

    Returns:
        Matching Plex item or None if not found / ambiguous
    """
    path = Path(stash_path)
    filename = path.name
    filename_lower = filename.lower()

    # Derive title variants from filename
    title_search = path.stem
    title_search = re.sub(r'\s*[-_]?\s*(WEBDL|WEB-DL|WEBRip|HDTV|BluRay|BDRip|DVDRip|720p|1080p|2160p|4K|HDR|DV).*$', '', title_search, flags=re.IGNORECASE)
    title_base = re.sub(r'\s*[-_]?\s*\d{4}-\d{2}-\d{2}\s*$', '', title_search)

    matches = []

    # Fast path: title search
    try:
        for title in [title_search, title_base]:
            if matches:
                break
            results = library.search(title=title)
            for item in results:
                if _item_has_file(item, filename_lower, exact=False, case_insensitive=True):
                    matches.append(item)
    except Exception as e:
        log_warn(f"Title search failed: {e}")

    # Slow fallback if needed
    if not matches:
        try:
            all_items = library.all()
            for item in all_items:
                if _item_has_file(item, filename_lower, exact=False, case_insensitive=True):
                    matches.append(item)
        except Exception as e:
            log_warn(f"Scan failed: {e}")

    if len(matches) == 1:
        return matches[0]
    return None


def find_plex_items_with_confidence(
    library: "LibrarySection",
    stash_path: str,
    plex_path_prefix: Optional[str] = None,
    stash_path_prefix: Optional[str] = None,
    library_cache: Optional["PlexCache"] = None,
    match_cache: Optional["MatchCache"] = None,
    debug_logging: bool = False,
    path_mappings: Optional[list] = None,
    full_path_matching: bool = True,
) -> tuple[MatchConfidence, Optional["Video"], list["Video"]]:
    """
    Find Plex item with confidence scoring and optional caching.

    Execution order with caches:
    1. Check match_cache for existing path-to-key mapping
    2. If hit, fetch item directly via library.fetchItem(key) (1 API call)
    3. If stale (item not found), invalidate cache and continue
    4. Fall back to title search, then all-items scan
    5. On successful match, store in match_cache for next time

    Args:
        library: Plex library section to search
        stash_path: File path from Stash
        plex_path_prefix: Reserved for future use (path translation not implemented)
        stash_path_prefix: Reserved for future use (path translation not implemented)
        library_cache: Optional PlexCache for library/search result caching
        match_cache: Optional MatchCache for path-to-key mapping caching
        debug_logging: Enable verbose debug logging for troubleshooting
        path_mappings: Optional (plex_prefix, stash_prefix) pairs used to
            translate the Stash path for full-path matching
        full_path_matching: When False, skip full-path narrowing and match by
            filename only (the pre-existing behaviour)

    Full-path matching:
        Filename matches are narrowed to items whose full path equals the
        Stash path (or its translations through ``path_mappings``). If the
        title search only found same-named files in other folders of the same
        tree, the library is searched for the exact path; a cached match that
        turns out to be such a file is dropped and re-matched. When Plex's
        paths are in a different tree (no path map for a Docker setup, say),
        or no exact match exists, the previous filename-only behaviour applies.

    Returns:
        Tuple of (confidence, best_match_or_none, all_candidates):
        - HIGH confidence + item: Single unique match found
        - LOW confidence + None: Multiple ambiguous matches (candidates list populated)
        - Raises PlexNotFound if no matches at all

    Raises:
        PlexNotFound: When no matching items found (allows retry logic)

    Example:
        >>> # Without caches (backward compatible)
        >>> confidence, item, candidates = find_plex_items_with_confidence(library, path)

        >>> # With caches (optimized)
        >>> from plex.cache import PlexCache, MatchCache
        >>> lib_cache = PlexCache("/data")
        >>> match_cache = MatchCache("/data")
        >>> confidence, item, candidates = find_plex_items_with_confidence(
        ...     library, path, library_cache=lib_cache, match_cache=match_cache
        ... )
    """
    from plex.exceptions import PlexNotFound
    from validation.obfuscation import obfuscate_path

    path = Path(stash_path)
    filename = path.name
    filename_lower = filename.lower()
    library_name = library.title

    # Check match_cache for existing mapping (fastest path)
    if match_cache is not None:
        cached_key = match_cache.get_match(library_name, stash_path)
        if cached_key is not None:
            log_debug(f"Match cache hit: {obfuscate_path(stash_path)} -> {cached_key}")
            try:
                # Fetch item directly by key (1 API call vs search)
                item = library.fetchItem(cached_key)
                if item is not None and full_path_matching:
                    # A match cached by filename alone (before full-path
                    # matching, or when the right file wasn't in Plex yet)
                    # may be a same-named file in another folder.
                    expected = expected_plex_paths(stash_path, path_mappings)
                    item_paths = _item_paths(item)
                    if (item_paths and not item_matches_path(item, expected)
                            and paths_comparable(item_paths, expected)):
                        log_debug(f"Cached match is not the exact file, re-matching: {obfuscate_path(stash_path)}")
                        match_cache.invalidate(library_name, stash_path)
                        item = None
                if item is not None:
                    log_info(f"Cache hit: {item.title}")
                    return (MatchConfidence.HIGH, item, [item])
            except Exception as e:
                # Item not found at cached key - cache is stale
                log_debug(f"Cached key stale, invalidating: {e}")
                match_cache.invalidate(library_name, stash_path)
        elif debug_logging:
            log_info(f"[DEBUG] Match cache MISS for: {obfuscate_path(stash_path)}")

    # Derive title variants from filename
    title_search = path.stem
    # Remove quality suffix (handles "WEBDL", "- WEBDL", "WEBDL-2160p", etc.)
    title_search = re.sub(r'\s*[-_]?\s*(WEBDL|WEB-DL|WEBRip|HDTV|BluRay|BDRip|DVDRip|720p|1080p|2160p|4K|HDR|DV).*$', '', title_search, flags=re.IGNORECASE)
    # Remove date suffix like "- 2026-01-30" or "2026-01-30"
    title_base = re.sub(r'\s*[-_]?\s*\d{4}-\d{2}-\d{2}\s*$', '', title_search)

    # Also try the parent directory name as a title source.
    # Plex often uses the folder name ("Shared Tension - 2026-03-11") when the
    # file's embedded title is absent, and users often organize into
    # Studio/Title - Date/filename.mp4 layouts.
    parent_name = path.parent.name
    title_from_parent = re.sub(r'\s*[-_]?\s*\d{4}-\d{2}-\d{2}\s*$', '', parent_name) if parent_name else None

    log_debug(f"Searching '{library_name}' for: {obfuscate_path(filename)}")
    if debug_logging:
        log_info(f"[DEBUG] Title variants: '{title_search}' / '{title_base}' / parent: '{title_from_parent}'")

    candidates = []

    # Build title search list — deduplicate while preserving order
    title_variants = []
    for t in [title_search, title_base, title_from_parent]:
        if t and t not in title_variants:
            title_variants.append(t)

    # Fast path: title search (with optional library_cache)
    try:
        for title in title_variants:
            if candidates:
                break
            if debug_logging:
                log_info(f"[DEBUG] Title search query: '{title}'")

            # Check library_cache for search results
            cached_results = None
            if library_cache is not None:
                cached_results = library_cache.get_search_results(library_name, title)

            if cached_results is not None:
                # Cache hit - match against cached data, then fetch actual items
                log_debug(f"Search cache hit: {len(cached_results)} results")
                for item_data in cached_results:
                    if _cached_item_has_file(item_data, filename_lower, case_insensitive=True):
                        # Found match in cache - fetch actual item
                        try:
                            actual_item = library.fetchItem(item_data['key'])
                            if actual_item is not None:
                                candidates.append(actual_item)
                                log_info(f"Found (cached): {actual_item.title}")
                        except Exception as e:
                            log_debug(f"Failed to fetch cached item {item_data['key']}: {e}")
            else:
                # Cache miss - do actual search
                results = library.search(title=title)
                if debug_logging:
                    log_info(f"[DEBUG] Search returned {len(results)} title match(es)")

                # Cache the results for next time
                if library_cache is not None:
                    library_cache.set_search_results(library_name, title, results)

                for item in results:
                    if _item_has_file(item, filename_lower, exact=False, case_insensitive=True):
                        candidates.append(item)
                        log_info(f"Found: {item.title}")
    except Exception as e:
        log_warn(f"Title search failed: {e}")

    # Slow fallback: scan all items if title search found nothing
    scanned_all = False
    if not candidates:
        if debug_logging:
            log_info("[DEBUG] No title matches, falling back to full library scan")
        candidates = _scan_library_by_filename(library, library_name, filename_lower, library_cache, debug_logging)
        scanned_all = True

    # Full-path matching: prefer the item whose full path is the Stash file.
    # A title search can surface a same-named file in another folder while
    # missing the right one, so when nothing matches exactly and Plex's paths
    # are in the same tree as the expected ones, look through the whole
    # library for the exact path before settling for a filename match. When
    # the trees differ (no path map for a Docker setup, say) the paths can't
    # be compared and the filename match stands, as before.
    if candidates and full_path_matching:
        expected = expected_plex_paths(stash_path, path_mappings)
        exact = [c for c in candidates if item_matches_path(c, expected)]
        candidate_paths = [p for c in candidates for p in _item_paths(c)]
        comparable = paths_comparable(candidate_paths, expected)
        if candidate_paths and not comparable:
            _hint_path_map(stash_path, candidate_paths)
        if not exact and not scanned_all and comparable:
            if debug_logging:
                log_info("[DEBUG] No exact path among title matches, scanning library for exact path")
            exact = _scan_library_for_paths(library, library_name, expected, library_cache, debug_logging)
        if exact:
            if len(exact) == 1:
                if debug_logging:
                    log_info(f"[DEBUG] HIGH confidence exact-path match: {exact[0].title}")
                else:
                    log_debug(f"HIGH confidence exact-path match for {obfuscate_path(filename)}")
                return (MatchConfidence.HIGH, exact[0], exact)
            candidates = exact
        elif debug_logging:
            log_info("[DEBUG] No exact path match, using filename match")

    # Scoring logic
    if len(candidates) == 0:
        raise PlexNotFound(f"No Plex item found for filename: {obfuscate_path(filename)}")
    elif len(candidates) == 1:
        if debug_logging:
            log_info(f"[DEBUG] HIGH confidence match: {candidates[0].title}")
        else:
            log_debug(f"HIGH confidence match for {obfuscate_path(filename)}")
        # NOTE: match_cache.set_match() is intentionally NOT called here.
        # The caller (_process_job) writes to match_cache AFTER _update_metadata
        # succeeds, so the cache only records fully-confirmed synced items.
        # Writing here (before metadata update) would cache matches whose
        # metadata was never pushed (e.g. process killed mid-sync), causing
        # subsequent cache-hits to silently skip re-pushing metadata because
        # Plex appears to already have "matching" auto-scanned values.
        return (MatchConfidence.HIGH, candidates[0], candidates)
    else:
        # Multiple matches - log warning with candidate paths
        candidate_paths = []
        for item in candidates:
            try:
                # Every part path: an item may hold several files (merged versions)
                item_paths = [
                    p.file for m in (getattr(item, 'media', None) or [])
                    for p in (getattr(m, 'parts', None) or [])
                    if getattr(p, 'file', None)
                ]
                if item_paths:
                    candidate_paths.append(item_paths)
            except (IndexError, AttributeError):
                candidate_paths.append(["<path unavailable>"])

        obfuscated_paths = [[obfuscate_path(p) for p in ps] for ps in candidate_paths]
        log_warn(
            f"LOW confidence match for '{obfuscate_path(filename)}': "
            f"{len(candidates)} candidates found - {obfuscated_paths}"
        )
        return (MatchConfidence.LOW, None, candidates)
