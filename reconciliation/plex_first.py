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

Paths are compared with forward and back slashes alike. When either side is
a Windows path (a drive letter or a network share) they are compared
ignoring case, as Windows does; two Linux paths must match exactly, since
Linux file names that differ only in case are different files.
"""

from typing import Any, Dict, List, NamedTuple, Optional

from shared.log import create_logger
from validation.scene_extractor import get_scene_file_paths

log_trace, log_debug, log_info, log_warn, log_error = create_logger("PlexFirst")

INDEX_PAGE_SIZE = 1000
DETAIL_CHUNK = 100


class PlexFirstResult(NamedTuple):
    scenes: List[dict]                 # Stash scenes whose first file is in Plex
    plex_files: "PathIndex"            # .get(stash_path) -> [PlexFile]
    plex_file_count: int               # files Plex listed
    not_in_stash: int                  # of those, how many no Stash scene has
    libraries: List[str]


def is_windows_path(path: str) -> bool:
    """A Windows path: a drive letter (C:/...) or a network share (//server/...), either slash."""
    p = (path or '').replace('\\', '/')
    return p.startswith('//') or (len(p) >= 2 and p[0].isalpha() and p[1] == ':')


def slashes(path: str) -> str:
    """The path with forward slashes and no trailing slash."""
    p = (path or '').replace('\\', '/')
    return p.rstrip('/') if len(p) > 1 else p


def normalize_path(path: str) -> str:
    """Compare form of a path on its own: forward slashes, and case-folded
    for Windows paths."""
    p = slashes(path)
    return p.lower() if is_windows_path(p) else p


def under(path: str, folder: str) -> bool:
    """Whether `path` is `folder` or inside it, by the comparison rule."""
    if is_windows_path(path) or is_windows_path(folder):
        path, folder = path.lower(), folder.lower()
    return path == folder or path.startswith(folder.rstrip('/') + '/')


class PathIndex:
    """Plex files by the Stash path each one maps to.

    Looked up by a Stash path: an exact match, or one ignoring case when
    either that Stash path or the Plex file's own path is a Windows path.
    """

    def __init__(self):
        self._exact: Dict[str, list] = {}
        self._folded: Dict[str, list] = {}   # lower-cased key -> [(key, plex is Windows)]

    def add(self, stash_path: str, plex_file) -> None:
        key = slashes(stash_path)
        if key not in self._exact:
            self._exact[key] = []
            self._folded.setdefault(key.lower(), []).append(
                (key, is_windows_path(plex_file.path) or is_windows_path(key)))
        self._exact[key].append(plex_file)

    def keys_for(self, stash_path: str) -> List[str]:
        """The stored keys a Stash path matches."""
        s = slashes(stash_path)
        if s in self._exact:
            return [s]
        any_case = is_windows_path(s)
        return [k for k, windows in self._folded.get(s.lower(), []) if any_case or windows]

    def get(self, stash_path: str, default=None) -> list:
        out = [pf for k in self.keys_for(stash_path or '') for pf in self._exact[k]]
        return out or ([] if default is None else default)

    def keys(self):
        return self._exact.keys()

    def __len__(self) -> int:
        return len(self._exact)

    def __bool__(self) -> bool:
        return bool(self._exact)


def stash_roots(locations: List[str], mappings, wanted: Optional[PathIndex] = None) -> Optional[List[str]]:
    """The Stash folders to search, in forward-slash form.

    Each library folder is path-mapped, and so is the Stash side of every
    path-map rule that lies inside one (a rule can be narrower than the
    library). Folders inside another one are dropped. None means search all
    of Stash: a library with no folders, a folder the path filter can't
    quote, or a mapped Plex file that falls under none of the folders.
    """
    from shared_lib.prefix_path_map import map_plex_to_stash

    if not locations:
        return None
    roots = []
    for loc in locations:
        roots.append(slashes(map_plex_to_stash(loc, mappings)))
        for plex_prefix, stash_prefix in mappings:
            if under(slashes(plex_prefix), slashes(loc)):
                roots.append(slashes(stash_prefix))
    if any(not r or '"' in r for r in roots):
        return None
    kept: List[str] = []
    for r in sorted(set(roots), key=len):
        if not any(under(r, k) for k in kept):
            kept.append(r)
    if wanted is not None and any(not any(under(k, r) for r in kept) for k in wanted.keys()):
        return None
    return kept


_INDEX_QUERY = """
    query Stash2PlexPathIndex($f: SceneFilterType, $p: FindFilterType) {
        findScenes(scene_filter: $f, filter: $p) {
            scenes { id files { path } }
        }
    }
"""


def stash_uses_backslashes(stash) -> bool:
    """Whether Stash stores paths with backslashes (Stash running on Windows),
    judged from one of its scenes."""
    data = stash.call_GQL(_INDEX_QUERY, {
        'f': {'id': {'value': 0, 'modifier': 'GREATER_THAN'}},
        'p': {'per_page': 1, 'page': 1, 'sort': 'id', 'direction': 'ASC'},
    }) or {}
    for scene in (data.get('findScenes') or {}).get('scenes') or []:
        for f in scene.get('files') or []:
            if f.get('path'):
                return '\\' in f['path']
    return False


def index_stash_paths(stash, wanted: PathIndex, roots: Optional[List[str]],
                      page_size: int = INDEX_PAGE_SIZE, backslashes: bool = False) -> Dict[str, str]:
    """Map each wanted key to the Stash scene that has that file.

    Pages through the scenes under `roots` (all scenes when None) by ID,
    asking only for IDs and file paths. `backslashes`: Stash stores paths
    with backslashes, so the folder filter must use them too.
    """
    found: Dict[str, str] = {}
    for root in (roots if roots is not None else [None]):
        last_id = 0
        while True:
            scene_filter: Dict[str, Any] = {'id': {'value': last_id, 'modifier': 'GREATER_THAN'}}
            if root is not None:
                # A quoted value is matched as one phrase anywhere in the path
                # (SQL LIKE, which ignores ASCII case): a superset of the
                # folder, narrowed by the exact check below.
                phrase = root.replace('/', '\\') if backslashes else root
                scene_filter['path'] = {'value': f'"{phrase}"', 'modifier': 'INCLUDES'}
            data = stash.call_GQL(_INDEX_QUERY, {
                'f': scene_filter,
                'p': {'per_page': page_size, 'page': 1, 'sort': 'id', 'direction': 'ASC'},
            }) or {}
            scenes = (data.get('findScenes') or {}).get('scenes') or []
            for scene in scenes:
                # Every file of a merged scene maps back to the scene
                for path in get_scene_file_paths(scene):
                    for key in wanted.keys_for(path):
                        found.setdefault(key, str(scene['id']))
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
        log_warn("No Plex movie libraries to work on")
        return PlexFirstResult([], PathIndex(), 0, 0, libraries)

    plex_files = PathIndex()
    count = 0
    for pf in iter_files(config.plex_url, config.plex_token, sections,
                         unmatched_only=unmatched_only, session=session, timeout=timeout):
        count += 1
        plex_files.add(map_plex_to_stash(pf.path, mappings), pf)
    what = "unmatched files" if unmatched_only else "files"
    log_info(f"Plex lists {count} {what} in {len(libraries)} library(s): {', '.join(libraries)}")
    if not plex_files:
        return PlexFirstResult([], plex_files, count, 0, libraries)

    locations = [loc for s in sections for loc in s.locations]
    if any(not s.locations for s in sections):
        locations = []
    roots = stash_roots(locations, mappings, plex_files)
    backslashes = roots is not None and stash_uses_backslashes(stash)
    index = index_stash_paths(stash, plex_files, roots, backslashes=backslashes)
    if not index and roots is not None:
        log_debug("Nothing found under the library folders; searching all of Stash")
        index = index_stash_paths(stash, plex_files, None)
    scene_ids = list(dict.fromkeys(index.values()))
    scenes = fetch_scenes(stash, scene_ids, fragment) if scene_ids else []

    not_in_stash = len(plex_files) - len(index)
    log_info(f"Found {len(index)} of them in Stash ({not_in_stash} not in Stash)")
    if not index:
        log_warn(
            "None of Plex's files were found in Stash. If Plex and Stash see the "
            "files under different folders, set plex_unmatched_path_map "
            "(e.g. '/plex/folder=>/stash/folder')."
        )
    return PlexFirstResult(scenes, plex_files, count, not_in_stash, libraries)
