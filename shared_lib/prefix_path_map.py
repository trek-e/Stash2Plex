"""
shared_lib.prefix_path_map — Bidirectional prefix-based path mapping.

Parses the ``plex_unmatched_path_map`` config setting into an ordered list
of ``(plex_prefix, stash_prefix)`` pairs, and applies them to translate a
path in either direction (first match wins).

This is the single implementation of the prefix-mapping logic used by:
    - reconciliation/engine.py (Plex -> Stash, for the unmatched pre-filter)
    - Stash2Plex.trigger_plex_scan_for_scene (Stash -> Plex, for scan paths)

Format: '/plex/prefix=>/stash/prefix; /plex2=>/stash2'

Note: this is a simple ordered prefix-substitution scheme, distinct from
shared_lib.path_mapper.PathMapper (regex-based, capture-group rules). It
mirrors the existing plex_unmatched_path_map config surface rather than
introducing a second, incompatible mapping mechanism.
"""
from typing import List, Optional, Tuple

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("PrefixPathMap")


def parse_prefix_mappings(raw: Optional[str]) -> List[Tuple[str, str]]:
    """Parse a `plex_unmatched_path_map`-style string into (plex, stash) prefix pairs.

    Args:
        raw: Raw config value, e.g. '/plex/prefix=>/stash/prefix; /plex2=>/stash2'

    Returns:
        Ordered list of (plex_prefix, stash_prefix) tuples. Empty list if
        `raw` is empty/None or contains no valid entries.
    """
    raw = (raw or '').strip()
    if not raw:
        return []

    pairs: List[Tuple[str, str]] = []
    for item in [x.strip() for x in raw.split(';') if x.strip()]:
        if '=>' not in item:
            log_warn(f"Invalid path map entry (missing '=>'): {item}")
            continue
        src, dst = item.split('=>', 1)
        src = src.strip().replace('\\', '/').rstrip('/')
        dst = dst.strip().replace('\\', '/').rstrip('/')
        if not src or not dst:
            continue
        if _has_traversal(src) or _has_traversal(dst):
            log_warn(f"Ignoring path map entry containing '..': {item}")
            continue
        pairs.append((src, dst))
    return pairs


def _has_traversal(path: str) -> bool:
    """True if the path has a '..' segment (path traversal)."""
    return '..' in path.replace('\\', '/').split('/')


def _is_windows_or_unc(path: str) -> bool:
    """Return True if normalized path is a Windows drive (C:/...) or UNC (//server/...) path."""
    return path.startswith('//') or (len(path) >= 2 and path[0].isalpha() and path[1] == ':')


def _apply_prefix(path: str, mappings: List[Tuple[str, str]]) -> str:
    """Apply the first matching (src, dst) prefix pair to `path`."""
    normalized = path.replace('\\', '/')
    if _has_traversal(normalized):
        return normalized  # never translate a path that climbs out of its prefix
    for src, dst in mappings:
        src_norm = src.replace('\\', '/').rstrip('/')
        dst_norm = dst.replace('\\', '/').rstrip('/')
        if not src_norm:
            continue
        if _is_windows_or_unc(src_norm) or _is_windows_or_unc(normalized):
            norm_cmp = normalized.lower()
            src_cmp = src_norm.lower()
        else:
            norm_cmp = normalized
            src_cmp = src_norm
        if norm_cmp.startswith(src_cmp + '/') or norm_cmp == src_cmp:
            return dst_norm + normalized[len(src_norm):]
    return normalized


def map_plex_to_stash(plex_path: str, mappings: List[Tuple[str, str]]) -> str:
    """Translate a Plex-side path to its Stash-side equivalent.

    Returns `plex_path` unchanged when no mapping matches (or none configured).
    """
    return _apply_prefix(plex_path, mappings)


def map_stash_to_plex(stash_path: str, mappings: List[Tuple[str, str]]) -> str:
    """Translate a Stash-side path to its Plex-side equivalent.

    Returns `stash_path` unchanged when no mapping matches (or none configured).
    """
    reversed_pairs = [(dst, src) for src, dst in mappings]
    return _apply_prefix(stash_path, reversed_pairs)


def stash_to_plex_candidates(stash_path: str, mappings: List[Tuple[str, str]]) -> List[str]:
    """Every Plex-side path a Stash file could appear under.

    Unlike :func:`map_stash_to_plex` (first match wins), this applies *every*
    mapping whose Stash prefix matches. One Stash prefix can sit on several Plex
    prefixes - for example a pooled ``/data`` mount in Stash whose files Plex
    sees under ``/mnt/disk1`` and ``/mnt/disk2`` - so the caller can check each
    one. Prefixes compare ignoring case when the path or the prefix is a
    Windows path, exactly otherwise, as the matcher compares the paths.

    When no mapping applies, the untranslated path is returned, for deployments
    where Plex and Stash see the same paths. When a mapping does apply, only the
    translated paths are returned: the Stash-side path then names a different
    place in Plex's view, and a file Plex has there is not this one.

    Returns:
        Normalized (forward-slash) paths, no duplicates.
    """
    normalized = stash_path.replace('\\', '/')
    if _has_traversal(normalized):
        return [normalized]
    results: List[str] = []
    for plex_prefix, stash_prefix in mappings:
        src = stash_prefix.replace('\\', '/').rstrip('/')
        dst = plex_prefix.replace('\\', '/').rstrip('/')
        if not src:
            continue
        if _is_windows_or_unc(src) or _is_windows_or_unc(normalized):
            path_cmp, src_cmp = normalized.casefold(), src.casefold()
        else:
            path_cmp, src_cmp = normalized, src
        if path_cmp == src_cmp or path_cmp.startswith(src_cmp + '/'):
            mapped = dst + normalized[len(src):]
            if mapped not in results:
                results.append(mapped)
    return results or [normalized]


def suggest_prefix_mapping(stash_path: str, plex_path: str) -> Optional[str]:
    """The mapping rule ('/plex/prefix=>/stash/prefix') that turns one path into the other.

    The two paths must end in the same file name and at least one folder,
    compared case-insensitively; what comes before that shared tail is each
    side's prefix. When that would leave Stash's prefix empty (Stash
    '/media2/...', Plex '/mnt/media2/...'), the top shared folder goes in the
    prefixes instead, since a mapping can't start at the root; likewise for
    Plex (Plex '/media/...', Stash '/data/media/...' gives '/media=>/data/media').

    Returns None when the paths share too little to tell where the mounts
    differ, or are already the same path.
    """
    stash_parts = stash_path.replace('\\', '/').rstrip('/').split('/')
    plex_parts = plex_path.replace('\\', '/').rstrip('/').split('/')
    shared = 0
    while (shared < min(len(stash_parts), len(plex_parts))
           and stash_parts[-1 - shared].casefold() == plex_parts[-1 - shared].casefold()):
        shared += 1
    # Leave at least one folder (or drive) of each path for its prefix: a
    # mapping can't start at the root, and parse_prefix_mappings drops one that tries.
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
