"""
reconciliation.plex_first — find the Stash scenes for the files in Plex.

Used by the tasks that cover a whole library (Sync All Scenes, Reconcile
Library (All), Reconcile Missing Metadata Only). They used to fetch every
Stash scene and look each one up in Plex; with a Stash much larger than the
Plex libraries that is mostly wasted, and a single request for every scene
can exhaust Stash's memory. Instead:

1. List the files in the chosen Plex libraries (plex.inventory, paged).
2. Translate each path to Stash's view with plex_unmatched_path_map.
3. Page through Stash's scenes under the libraries' folders, asking only for
   each scene's ID and file paths, and keep the scenes whose first file is
   one of Plex's. Paging is by ID (id > last seen), so every page costs the
   same and the memory used is bounded by the matches.
4. Fetch the full details of just those scenes, 100 at a time.

A scene counts as in Plex when its first file is, matching how the rest of
the plugin picks a scene's file.
"""

from typing import Any, Dict, List, NamedTuple, Optional

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("PlexFirst")

INDEX_PAGE_SIZE = 1000
DETAIL_CHUNK = 100


class PlexFirstResult(NamedTuple):
    scenes: List[dict]                 # Stash scenes whose first file is in Plex
    plex_files: Dict[str, list]        # normalized Stash path -> [PlexFile]
    plex_file_count: int               # files Plex listed
    not_in_stash: int                  # of those, how many no Stash scene has
    libraries: List[str]


def normalize_path(path: str) -> str:
    """Compare form of a path: forward slashes, and case-folded for Windows
    drive and UNC paths, whose file systems ignore case."""
    p = (path or '').replace('\\', '/')
    if p.startswith('//') or (len(p) >= 2 and p[0].isalpha() and p[1] == ':'):
        return p.lower()
    return p


def stash_roots(locations: List[str], mappings) -> Optional[List[str]]:
    """The Stash folders to search: the libraries' folders, path-mapped.

    Folders inside another one are dropped. None means search all of Stash
    (a library with no folders, or a folder the path filter can't quote).
    """
    from shared_lib.prefix_path_map import map_plex_to_stash

    roots = []
    for loc in locations:
        root = normalize_path(map_plex_to_stash(loc, mappings)).rstrip('/')
        if not root or '"' in root:
            return None
        roots.append(root)
    if not roots:
        return None
    roots = sorted(set(roots), key=len)
    kept: List[str] = []
    for r in roots:
        if not any(r == k or r.startswith(k + '/') for k in kept):
            kept.append(r)
    return kept


_INDEX_QUERY = """
    query Stash2PlexPathIndex($f: SceneFilterType, $p: FindFilterType) {
        findScenes(scene_filter: $f, filter: $p) {
            scenes { id files { path } }
        }
    }
"""


def index_stash_paths(stash, wanted, roots: Optional[List[str]],
                      page_size: int = INDEX_PAGE_SIZE) -> Dict[str, str]:
    """Map each wanted (normalized) path to the Stash scene whose first file it is.

    Pages through the scenes under `roots` (all scenes when None) by ID,
    asking only for IDs and file paths.
    """
    found: Dict[str, str] = {}
    for root in (roots if roots is not None else [None]):
        last_id = 0
        while True:
            scene_filter: Dict[str, Any] = {'id': {'value': last_id, 'modifier': 'GREATER_THAN'}}
            if root is not None:
                # A quoted value is matched as one phrase anywhere in the path:
                # a superset of the folder, narrowed by the exact check below.
                scene_filter['path'] = {'value': f'"{root}"', 'modifier': 'INCLUDES'}
            data = stash.call_GQL(_INDEX_QUERY, {
                'f': scene_filter,
                'p': {'per_page': page_size, 'page': 1, 'sort': 'id', 'direction': 'ASC'},
            }) or {}
            scenes = (data.get('findScenes') or {}).get('scenes') or []
            for scene in scenes:
                files = scene.get('files') or []
                if not files or not files[0].get('path'):
                    continue
                key = normalize_path(files[0]['path'])
                if key in wanted and key not in found:
                    found[key] = str(scene['id'])
            if len(scenes) < page_size:
                break
            last_id = int(scenes[-1]['id'])
    return found


def fetch_scenes(stash, scene_ids: List[str], fragment: str,
                 chunk_size: int = DETAIL_CHUNK) -> List[dict]:
    """Full details of the given scenes, `chunk_size` at a time.

    Stash fails a whole findScenes(ids:) query if any ID no longer exists
    (deleted meanwhile), so a failed chunk is fetched one scene at a time.
    """
    many = f"""
        query Stash2PlexScenesById($ids: [ID!], $filter: FindFilterType) {{
            findScenes(ids: $ids, filter: $filter) {{ scenes {{ {fragment} }} }}
        }}
    """
    one = f"""
        query Stash2PlexSceneById($id: ID!) {{ findScene(id: $id) {{ {fragment} }} }}
    """
    out: List[dict] = []
    for start in range(0, len(scene_ids), chunk_size):
        chunk = [str(i) for i in scene_ids[start:start + chunk_size]]
        try:
            data = stash.call_GQL(many, {
                'ids': chunk, 'filter': {'per_page': len(chunk), 'page': 1},
            }) or {}
            out.extend((data.get('findScenes') or {}).get('scenes') or [])
            continue
        except Exception as e:
            log_debug(f"Batch scene fetch failed ({e}); fetching {len(chunk)} one by one")
        for scene_id in chunk:
            scene = (stash.call_GQL(one, {'id': scene_id}) or {}).get('findScene')
            if scene:
                out.append(scene)
    return out


def collect(config, stash, fragment: str, unmatched_only: bool = False,
            session=None, libraries: Optional[List[str]] = None) -> PlexFirstResult:
    """Stash scenes for the files in the configured Plex libraries.

    Args:
        config: Stash2PlexConfig (plex_url, plex_token, plex_libraries,
            plex_unmatched_path_map, plex_read_timeout).
        stash: Stash interface with call_GQL.
        fragment: Scene fields to fetch for the matches.
        unmatched_only: Only Plex items its agent hasn't matched.
        libraries: Library names to use instead of the plex_library setting.
    """
    from plex.inventory import list_sections, iter_files
    from shared_lib.prefix_path_map import parse_prefix_mappings, map_plex_to_stash

    timeout = float(getattr(config, 'plex_read_timeout', 30.0) or 30.0)
    mappings = parse_prefix_mappings(getattr(config, 'plex_unmatched_path_map', None))
    sections = list_sections(config.plex_url, config.plex_token,
                             names=libraries or getattr(config, 'plex_libraries', None) or None,
                             session=session, timeout=timeout)
    libraries = [s.title for s in sections]
    if not sections:
        log_warn("No Plex movie or show libraries to work on")
        return PlexFirstResult([], {}, 0, 0, libraries)

    plex_files: Dict[str, list] = {}
    count = 0
    for pf in iter_files(config.plex_url, config.plex_token, sections,
                         unmatched_only=unmatched_only, session=session, timeout=timeout):
        count += 1
        key = normalize_path(map_plex_to_stash(pf.path, mappings))
        plex_files.setdefault(key, []).append(pf)
    what = "unmatched files" if unmatched_only else "files"
    log_info(f"Plex lists {count} {what} in {len(libraries)} library(s): {', '.join(libraries)}")
    if not plex_files:
        return PlexFirstResult([], {}, count, 0, libraries)

    locations = [loc for s in sections for loc in s.locations]
    if any(not s.locations for s in sections):
        locations = []
    roots = stash_roots(locations, mappings)
    index = index_stash_paths(stash, plex_files, roots)
    scenes = fetch_scenes(stash, list(index.values()), fragment) if index else []

    not_in_stash = len(plex_files) - len(index)
    log_info(f"Found {len(index)} of them in Stash ({not_in_stash} not in Stash)")
    if plex_files and not index:
        log_warn(
            "None of Plex's files were found in Stash. If Plex and Stash see the "
            "files under different folders, set plex_unmatched_path_map "
            "(e.g. '/plex/folder=>/stash/folder')."
        )
    return PlexFirstResult(scenes, plex_files, count, not_in_stash, libraries)
