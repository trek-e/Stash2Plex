"""
plex.inventory — list the files in Plex libraries, a page at a time.

The "All" tasks (Sync All Scenes, Reconcile Library (All), Reconcile Missing
Metadata Only) start from this list instead of from every scene in Stash:
only files Plex has can be updated, and listing a library takes a few paged
requests where asking Stash for every scene can be huge.

Each item carries what reconciliation needs to tell whether Plex has any
metadata for it, in the shape `reconciliation.detector.has_meaningful_metadata`
reads (studio, performers, tags, details, date, rating100). A library listing
includes only the first few genres and actors of each item, which is enough
to tell "some" from "none".
"""

import xml.etree.ElementTree as ET
from typing import Any, Dict, Iterator, List, NamedTuple, Optional

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("PlexInventory")

# Library types that can hold scenes, and the item type to list for each.
# Only movie libraries (Plex's "Other Videos" libraries are movie libraries
# too): the worker's search finds shows, not episodes, in a TV library, so a
# scene listed there could be synced by Sync All but by nothing else.
_ITEM_TYPE = {'movie': 1}

PAGE_SIZE = 500


class PlexSection(NamedTuple):
    key: str
    title: str
    type: str
    locations: List[str]


class PlexFile(NamedTuple):
    library: str             # library title, as the match cache keys it
    key: str                 # item key, e.g. /library/metadata/123
    path: str                # file path as Plex sees it
    metadata: Dict[str, Any]


def _get_xml(session, base_url: str, token: str, path: str, params: Optional[dict], timeout: float):
    resp = session.get(
        base_url.rstrip('/') + path,
        params=params or {},
        headers={'X-Plex-Token': token, 'Accept': 'application/xml'},
        timeout=timeout,
    )
    resp.raise_for_status()
    return ET.fromstring(resp.content)


def _session(session):
    if session is not None:
        return session
    import requests
    return requests.Session()


def list_sections(
    base_url: str,
    token: str,
    names: Optional[List[str]] = None,
    session=None,
    timeout: float = 30.0,
) -> List[PlexSection]:
    """The movie libraries to work on (including "Other Videos" ones).

    With `names` (the plex_library setting), those libraries in that order;
    names Plex doesn't have, and libraries of other types (TV, music,
    photos), are logged and skipped. Without, every movie library.
    """
    root = _get_xml(_session(session), base_url, token, '/library/sections', None, timeout)
    found = []
    for d in root.findall('Directory'):
        found.append(PlexSection(
            key=d.get('key', ''),
            title=d.get('title', ''),
            type=d.get('type', ''),
            locations=[loc.get('path') for loc in d.findall('Location') if loc.get('path')],
        ))
    if not names:
        return [s for s in found if s.type in _ITEM_TYPE and s.key]

    # Matched ignoring case and surrounding spaces, as plexapi's
    # library.section() (which the worker uses) does.
    by_title = {}
    for s in found:
        by_title.setdefault(s.title.strip().lower(), s)
    chosen, missing = [], []
    for name in names:
        section = by_title.get(name.strip().lower())
        if section is None:
            missing.append(name)
        elif section.type not in _ITEM_TYPE:
            kind = 'TV' if section.type == 'show' else section.type
            log_warn(f"Plex library '{name}' is a {kind} library; Stash2Plex syncs scenes "
                     f"to movie and Other Videos libraries only, so it is skipped")
        else:
            if section not in chosen:
                chosen.append(section)
    if missing:
        log_warn(f"Libraries not found in Plex: {missing}")
    return chosen


def item_metadata(video) -> Dict[str, Any]:
    """Metadata of one listed item, in has_meaningful_metadata's shape."""
    metadata: Dict[str, Any] = {}
    if video.get('studio'):
        metadata['studio'] = video.get('studio')
    actors = [r.get('tag') for r in video.findall('Role') if r.get('tag')]
    if actors:
        metadata['performers'] = actors
    genres = [g.get('tag') for g in video.findall('Genre') if g.get('tag')]
    if genres:
        metadata['tags'] = genres
    if video.get('summary'):
        metadata['details'] = video.get('summary')
    if video.get('year'):
        metadata['date'] = video.get('year')
    elif video.get('originallyAvailableAt'):
        metadata['date'] = video.get('originallyAvailableAt')
    if video.get('userRating') is not None:
        try:
            metadata['rating100'] = int(float(video.get('userRating')) * 10)
        except (TypeError, ValueError):
            pass
    return metadata


def iter_files(
    base_url: str,
    token: str,
    sections: List[PlexSection],
    unmatched_only: bool = False,
    session=None,
    timeout: float = 30.0,
    page_size: int = PAGE_SIZE,
) -> Iterator[PlexFile]:
    """Every file in the given libraries, fetched `page_size` items at a time.

    With `unmatched_only`, only items Plex's agent hasn't matched (the
    library's "unmatched" filter).
    """
    session = _session(session)
    for section in sections:
        item_type = _ITEM_TYPE.get(section.type)
        if item_type is None:
            continue
        start = 0
        while True:
            params = {
                'type': item_type,
                'X-Plex-Container-Start': start,
                'X-Plex-Container-Size': page_size,
            }
            if unmatched_only:
                params['unmatched'] = 1
            root = _get_xml(session, base_url, token,
                            f'/library/sections/{section.key}/all', params, timeout)
            videos = root.findall('Video')
            for video in videos:
                key = video.get('key') or (
                    f"/library/metadata/{video.get('ratingKey')}" if video.get('ratingKey') else None)
                if not key:
                    continue
                metadata = item_metadata(video)
                for part in video.findall('./Media/Part'):
                    if part.get('file'):
                        yield PlexFile(section.title, key, part.get('file'), metadata)
            try:
                total = int(root.get('totalSize'))
            except (TypeError, ValueError):
                total = None
            start += len(videos)
            if not videos or (total is not None and start >= total) or (total is None and len(videos) < page_size):
                break
