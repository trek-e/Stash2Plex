"""
Extract metadata from Stash GraphQL scene responses into flat job data.

Centralizes the scene-to-job-data transformation that was duplicated across
Stash2Plex.py (bulk sync), hooks/handlers.py (event capture), and
reconciliation/engine.py (gap detection).
"""

from typing import Any, Optional


def extract_scene_metadata(scene: dict[str, Any]) -> dict[str, Any]:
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
        p.get('name') for p in performers
        if isinstance(p, dict) and p.get('name')
    ]

    tags = scene.get('tags') or []
    data['tags'] = [
        t.get('name') for t in tags
        if isinstance(t, dict) and t.get('name')
    ]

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
    files = scene.get('files', [])
    if not files or not isinstance(files[0], dict):
        return None
    return files[0].get('path')
