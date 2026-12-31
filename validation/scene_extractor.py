"""
Extract metadata from Stash GraphQL scene responses into flat job data.

Centralizes the scene-to-job-data transformation that was duplicated across
Stash2Plex.py (bulk sync), hooks/handlers.py (event capture), and
reconciliation/engine.py (gap detection).
"""

import re
from typing import Any, Optional


def parse_directors(raw: Any) -> list[str]:
    """Normalize Stash's director string (or list) into unique director names.

    Splits on commas and semicolons, strips whitespace, drops empties, and
    deduplicates case-insensitively while preserving order. Never splits on
    '&' or 'and'.
    """
    if raw is None:
        return []
    parts = raw if isinstance(raw, (list, tuple)) else [raw]
    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        for item in re.split(r'[,;]', part):
            name = item.strip()
            if not name:
                continue
            key = name.casefold()
            if key not in seen:
                seen.add(key)
                result.append(name)
    return result


def format_performer_name(performer: Any, include_disambiguation: bool = False) -> Optional[str]:
    """Performer name for Plex, optionally with the Stash disambiguation.

    "Mike" with disambiguation "2" becomes "Mike (2)" so Plex keeps
    same-named performers apart. Returns None when there is no name.
    """
    if not isinstance(performer, dict):
        return None
    name = performer.get('name')
    if not name:
        return None
    if include_disambiguation:
        disambig = performer.get('disambiguation')
        if isinstance(disambig, str) and disambig.strip():
            return f"{name} ({disambig.strip()})"
    return name


def extract_scene_metadata(scene: dict[str, Any], include_disambiguation: bool = False) -> dict[str, Any]:
    """Extract flat metadata dict from a Stash GraphQL scene response.

    Handles nested fields (studio, performers, tags, paths) and normalizes
    them into the flat format expected by the sync queue.

    Args:
        scene: Stash GraphQL scene object with nested fields.

    Returns:
        Dict with keys: title, details, date, rating100, and optionally
        studio, performers, tags, poster_url, background_url.
    """
    data: dict[str, Any] = {
        'title': scene.get('title'),
        'details': scene.get('details'),
        'date': scene.get('date'),
        'rating100': scene.get('rating100'),
    }

    # These three keys are ALWAYS emitted, even when empty. The sync layer
    # (worker/processor.py) distinguishes "key absent" (preserve existing Plex
    # value) from "key present and empty" (clear it) — omitting the key here
    # for an emptied field would make a deliberate removal in Stash look
    # identical to a field the caller simply didn't mention, so Plex would
    # never learn the field was cleared. The has_meaningful_metadata() quality
    # gate (validation/quality.py) is what protects the stash-box identify
    # race, not this extractor — do not reintroduce truthiness guards here.
    studio = scene.get('studio')
    data['studio'] = studio.get('name') if isinstance(studio, dict) else None

    performers = scene.get('performers') or []
    data['performers'] = [
        n for n in (format_performer_name(p, include_disambiguation) for p in performers)
        if n
    ]

    tags = scene.get('tags') or []
    data['tags'] = [
        t.get('name') for t in tags
        if isinstance(t, dict) and t.get('name')
    ]

    data['director'] = parse_directors(scene.get('director'))

    paths = scene.get('paths', {})
    if isinstance(paths, dict) and paths:
        # The screenshot is the scene's only still image in Stash, so it is
        # the background as well as the poster (as the worker's deferred
        # hydration does). paths.preview is the scene's preview video (MP4),
        # not an image, and Stash answers 403 for it when previews haven't
        # been generated.
        if paths.get('screenshot'):
            data['poster_url'] = paths['screenshot']
            data['background_url'] = paths['screenshot']

    return data


def get_scene_file_path(scene: dict[str, Any]) -> Optional[str]:
    """Extract the primary file path from a Stash scene response.

    Args:
        scene: Stash GraphQL scene object with 'files' field.

    Returns:
        File path string, or None if no files present.
    """
    paths = get_scene_file_paths(scene)
    return paths[0] if paths else None


def get_scene_file_paths(scene: dict[str, Any]) -> list[str]:
    """All file paths of a Stash scene (a merged scene has several).

    Order-preserving, without empty paths or duplicates.
    """
    paths: list[str] = []
    for f in scene.get('files') or []:
        path = f.get('path') if isinstance(f, dict) else None
        if path and path not in paths:
            paths.append(path)
    return paths
