"""
Studio and network collections.

Stash2Plex puts every scene in a Plex collection named after its studio. This
module works out which collections a scene belongs in and dresses them up:

- names: the studio's collection, with an optional prefix ("Site: Brazzers"),
  and optionally one for the studio's parent studio ("Network: Aylo").
- details: the collection's summary comes from the studio's description in
  Stash, and its poster from the studio's logo, padded to Plex's 2:3 poster
  shape. Studios without a usable logo can get a card with their name on it.

It never overwrites something a user chose in Plex. A poster is uploaded only
when the collection shows Plex's tiled default, or still shows the poster this
plugin uploaded before and the studio's logo has changed since. A summary or
sort title is written only when the collection has none of its own, or still
has the one this plugin wrote. What the plugin wrote is kept, per library, in
collection_art.json in the data folder.

Plex collections belong to one library, so the same studio has a collection in
every library that holds its scenes; each is handled on its own.

Studio details come from Stash's GraphQL API and are cached by studio name for
the life of the worker, so a bulk sync asks Stash once per studio rather than
once per scene. Each collection is dressed at most once per worker run.
"""

import hashlib
import json
import os
import socket
import time
import urllib.error
import urllib.request

from shared.http_safety import safe_urlopen, read_limited, DEFAULT_MAX_JSON_BYTES
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from plex import collection_art

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("Collections")

REGISTRY_FILE = 'collection_art.json'

# Bump when the look of generated posters changes, so collections still
# showing an older generated poster get the new one.
_ART_VERSION = '1'

# After Stash fails to answer, lookups fail fast for this long instead of
# each waiting for a timeout.
_STASH_RETRY_SECONDS = 60

# The registry is written at most this often during a run (and at the end).
_SAVE_INTERVAL_SECONDS = 10

# A collection that fails to dress this many times in one run is left alone
# until the next run.
_MAX_ATTEMPTS = 3

_STUDIO_FIELDS = 'id name details image_path'
_FIND_STUDIO_BY_NAME = """
query FindStudioByName($name: String!) {
  findStudios(studio_filter: {name: {value: $name, modifier: EQUALS}}, filter: {per_page: 10}) {
    studios { %s parent_studio { %s } }
  }
}
""" % (_STUDIO_FIELDS, _STUDIO_FIELDS)
_FIND_SCENE_STUDIO = """
query FindSceneStudio($id: ID!) {
  findScene(id: $id) {
    studio { %s parent_studio { %s } }
  }
}
""" % (_STUDIO_FIELDS, _STUDIO_FIELDS)


def _clean_name(name: str) -> str:
    """A studio name as sync jobs carry it: cleaned up for Plex."""
    from validation.sanitizers import sanitize_for_plex
    return sanitize_for_plex(name, max_length=255) or name


@dataclass(frozen=True)
class StudioInfo:
    """What Stash knows about a studio, as far as collections need it."""
    name: str
    details: str = ''
    image_url: str = ''
    parent: Optional['StudioInfo'] = None

    @property
    def has_logo(self) -> bool:
        # Stash serves a placeholder SVG for studios without an image and
        # marks the URL with default=true.
        return bool(self.image_url) and 'default=true' not in self.image_url

    @classmethod
    def from_graphql(cls, studio: Optional[dict]) -> Optional['StudioInfo']:
        if not isinstance(studio, dict) or not studio.get('name'):
            return None
        return cls(
            name=studio['name'],
            details=(studio.get('details') or '').strip(),
            image_url=studio.get('image_path') or '',
            parent=cls.from_graphql(studio.get('parent_studio')),
        )


@dataclass(frozen=True)
class CollectionPlan:
    """The collections one scene belongs in.

    complete is False when the studio couldn't be looked up and network
    collections are on, so the network collection is unknown: callers must
    not take the scene out of collections they don't list.

    looked_up is False when Stash couldn't be asked about the studio. The
    studio's details are then unknown, and its collections aren't dressed.
    """
    names: Tuple[str, ...]
    studios: Dict[str, Tuple[StudioInfo, str]]  # collection name -> (studio, prefix)
    complete: bool = True
    looked_up: bool = True

    def only(self, names) -> 'CollectionPlan':
        """The same plan limited to the collections named (case-insensitively)."""
        keep = {n.casefold() for n in names}
        kept = tuple(n for n in self.names if n.casefold() in keep)
        return CollectionPlan(kept, {n: self.studios[n] for n in kept}, self.complete, self.looked_up)


class StashUnavailable(RuntimeError):
    """Stash didn't answer a studio lookup."""


class StashStudioLookup:
    """Looks up studios in Stash by name, caching each answer."""

    def __init__(self, config):
        self.config = config
        self._cache: Dict[str, StudioInfo] = {}
        self._down_until = 0.0

    def _graphql(self, query: str, variables: dict) -> dict:
        stash_url = getattr(self.config, 'stash_url', None)
        if not isinstance(stash_url, str) or not stash_url:
            raise RuntimeError('stash_url is not configured')
        req = urllib.request.Request(
            f"{stash_url.rstrip('/')}/graphql",
            data=json.dumps({'query': query, 'variables': variables}).encode(),
            headers={'Content-Type': 'application/json'},
        )
        api_key = getattr(self.config, 'stash_api_key', None)
        if isinstance(api_key, str) and api_key:
            req.add_header('ApiKey', api_key)
        session_cookie = getattr(self.config, 'stash_session_cookie', None)
        if isinstance(session_cookie, str) and session_cookie:
            req.add_header('Cookie', session_cookie)
        with safe_urlopen(req, timeout=10) as resp:
            body = json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES).decode())
        if body.get('errors'):
            raise RuntimeError(f"Stash GraphQL error: {body['errors']}")
        return body.get('data') or {}

    def _query(self, query: str, variables: dict) -> dict:
        """_graphql, failing fast for a while after Stash stops answering."""
        if time.monotonic() < self._down_until:
            raise StashUnavailable('Stash did not answer recently; retrying shortly')
        try:
            return self._graphql(query, variables)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            self._down_until = time.monotonic() + _STASH_RETRY_SECONDS
            raise StashUnavailable(f'Stash did not answer: {e}') from e

    def lookup(self, name: str, scene_id=None) -> Optional[StudioInfo]:
        """The studio called name, or None if Stash has no such studio.

        Matching is by exact name first, then ignoring case, then comparing
        names cleaned up as sync jobs clean them (smart quotes made plain and
        so on). If none matches, the scene's own studio is used when its name
        fits. Only found studios are cached. Raises if Stash can't be asked.
        """
        key = name.casefold()
        if key in self._cache:
            return self._cache[key]

        def fits(studio) -> bool:
            candidate = (studio or {}).get('name') or ''
            return candidate.casefold() == key or _clean_name(candidate).casefold() == key

        data = self._query(_FIND_STUDIO_BY_NAME, {'name': name})
        studios = ((data.get('findStudios') or {}).get('studios')) or []
        match = next((s for s in studios if s.get('name') == name), None)
        if match is None:
            match = next((s for s in studios if fits(s)), None)
        if match is None and scene_id is not None:
            scene = self._query(_FIND_SCENE_STUDIO, {'id': str(scene_id)}).get('findScene') or {}
            # The scene may have moved to another studio since the job was
            # queued; only its own studio of this name will do.
            if fits(scene.get('studio')):
                match = scene.get('studio')
        info = StudioInfo.from_graphql(match)
        if info is not None:
            self._cache[key] = info
        return info


def _strip_prefix(name: str, prefix: str) -> str:
    return name[len(prefix):] if prefix and name.startswith(prefix) else name


def _section_key(section) -> str:
    key = getattr(section, 'key', None)
    return str(key) if isinstance(key, (str, int)) else ''


class StudioCollections:
    """Works out and dresses the studio and network collections."""

    def __init__(
        self,
        config,
        data_dir: Optional[str],
        fetch_image: Callable[[str], Optional[bytes]],
        lookup: Optional[StashStudioLookup] = None,
    ):
        self.config = config
        self.data_dir = data_dir
        self.fetch_image = fetch_image
        self.lookup = lookup or StashStudioLookup(config)
        self._dressed: set = set()
        self._attempts: Dict[str, int] = {}
        self._registry: Optional[dict] = None
        self._studio_names: Dict[str, bool] = {}
        self._dirty = False
        self._last_save = 0.0

    # ----- settings -----

    def _setting(self, name, default):
        value = getattr(self.config, name, default)
        return value if isinstance(value, type(default)) else default

    @property
    def site_prefix(self) -> str:
        return self._setting('collection_site_prefix', '')

    @property
    def network_prefix(self) -> str:
        return self._setting('collection_network_prefix', '')

    @property
    def network_enabled(self) -> bool:
        return self._setting('collection_network', False)

    @property
    def details_enabled(self) -> bool:
        return self._setting('collection_details', True)

    @property
    def text_posters(self) -> bool:
        return self._setting('collection_text_posters', False)

    @property
    def sort_ignore_prefix(self) -> bool:
        return self._setting('collection_sort_ignore_prefix', False)

    # ----- which collections -----

    def plan(self, studio_name: str, scene_id=None) -> CollectionPlan:
        """The collections a scene from studio_name belongs in."""
        site_name = f"{self.site_prefix}{studio_name}"
        info = None
        looked_up = True
        if self.network_enabled or self.details_enabled:
            try:
                info = self.lookup.lookup(studio_name, scene_id=scene_id)
            except Exception as e:
                looked_up = False
                log_warn(f"Could not look up studio '{studio_name}' in Stash: {e}")
        # Without the studio we can't name its network, so the caller must
        # leave the scene's other collections alone this time.
        complete = not (self.network_enabled and info is None)

        names = [site_name]
        studios: Dict[str, Tuple[StudioInfo, str]] = {
            site_name: (info or StudioInfo(name=studio_name), self.site_prefix),
        }
        if self.network_enabled and info is not None and info.parent is not None:
            network_name = f"{self.network_prefix}{_clean_name(info.parent.name)}"
            if network_name.casefold() != site_name.casefold():
                names.append(network_name)
                studios[network_name] = (info.parent, self.network_prefix)
        return CollectionPlan(names=tuple(names), studios=studios, complete=complete, looked_up=looked_up)

    def managed(self, plex_item, names) -> List[str]:
        """The names among names that are collections this plugin makes.

        Only these are ever taken off a scene; its other collections belong
        to the user or another tool. A collection counts as this plugin's
        when it is in the plugin's records for the item's library, when its
        name starts with the site or network prefix, or when it is named
        after a studio in Stash (the names older versions, and an empty
        prefix, give). When Stash can't be asked, a name that needs asking
        doesn't count, so nothing that may be the user's is taken off.
        """
        names = [n for n in names or [] if n]
        if not names:
            return []
        try:
            section_key = _section_key(plex_item.section())
        except Exception as e:
            log_debug(f"Could not reach the Plex library to read collection records: {e}")
            section_key = None
        registry = self._load_registry() if section_key else {}
        prefixes = [p.casefold() for p in (self.site_prefix, self.network_prefix) if p.strip()]
        ours = []
        for name in names:
            if section_key and self._key(section_key, name) in registry:
                ours.append(name)
            elif any(name.casefold().startswith(p) for p in prefixes):
                ours.append(name)
            elif self._is_studio(name):
                ours.append(name)
        return ours

    def _is_studio(self, name: str) -> bool:
        """True if Stash has a studio called name. Answers are kept for the
        run; a failed lookup isn't, so the name is asked about again."""
        key = name.casefold()
        if key not in self._studio_names:
            try:
                self._studio_names[key] = self.lookup.lookup(name) is not None
            except Exception as e:
                log_debug(f"Could not ask Stash whether '{name}' is a studio, keeping it: {e}")
                return False
        return self._studio_names[key]

    # ----- registry of what this plugin wrote -----

    @staticmethod
    def _key(section_key: str, name: str) -> str:
        return f"{section_key}|{name.casefold()}"

    def _registry_path(self) -> Optional[str]:
        return os.path.join(self.data_dir, REGISTRY_FILE) if self.data_dir else None

    def _load_registry(self) -> dict:
        if self._registry is None:
            self._registry = {}
            path = self._registry_path()
            if path and os.path.exists(path):
                try:
                    with open(path) as f:
                        loaded = json.load(f)
                    if not isinstance(loaded, dict) or not isinstance(loaded.get('collections'), dict):
                        raise ValueError('unexpected layout')
                    self._registry = loaded['collections']
                except Exception as e:
                    # Keep the unreadable file for inspection rather than
                    # overwriting it on the next save.
                    bad = f"{path}.bad"
                    log_warn(f"Could not read {REGISTRY_FILE} ({e}); moved it to {bad} and starting afresh")
                    try:
                        os.replace(path, bad)
                    except OSError:
                        pass
        return self._registry

    def _record(self, key: str, entry: Optional[dict]) -> None:
        """Store (or with None, forget) what the plugin wrote to a collection."""
        registry = self._load_registry()
        if entry is None:
            registry.pop(key, None)
        else:
            registry[key] = entry
        self._dirty = True
        if time.monotonic() - self._last_save >= _SAVE_INTERVAL_SECONDS:
            self.flush()

    def flush(self) -> None:
        """Write the registry if anything changed since it was last written."""
        path = self._registry_path()
        if not self._dirty or not path:
            return
        tmp = f"{path}.tmp"
        try:
            with open(tmp, 'w') as f:
                json.dump({'collections': self._registry or {}}, f, indent=1, sort_keys=True)
            os.replace(tmp, path)
            self._dirty = False
            self._last_save = time.monotonic()
        except Exception as e:
            log_warn(f"Could not save {REGISTRY_FILE}: {e}")

    # ----- dressing collections -----

    def dress(self, plex_item, plan: CollectionPlan) -> None:
        """Set summary, sort title and poster on the plan's collections.

        Each collection is handled once per run once it succeeds; one that
        isn't found or fails is tried again with a later scene, a few times.
        Errors are logged, never raised: a collection's looks must not fail a
        scene's sync.
        """
        if not plan.names or not plan.looked_up:
            return
        if not self.details_enabled and not self.sort_ignore_prefix:
            return
        try:
            section = plex_item.section()
        except Exception as e:
            log_warn(f"Could not reach the Plex library to dress collections: {e}")
            return
        section_key = _section_key(section)
        for name in plan.names:
            key = self._key(section_key, name)
            if key in self._dressed or self._attempts.get(key, 0) >= _MAX_ATTEMPTS:
                continue
            self._attempts[key] = self._attempts.get(key, 0) + 1
            try:
                collection = section.collection(name)
            except Exception as e:
                log_debug(f"Collection '{name}' not found in Plex yet, not dressing it: {e}")
                continue
            studio, prefix = plan.studios[name]
            try:
                self._dress_one(collection, key, name, studio, prefix)
                self._dressed.add(key)
            except Exception as e:
                log_warn(f"Could not dress collection '{name}': {e}")

    def _dress_one(self, collection, key: str, name: str, studio: StudioInfo, prefix: str) -> None:
        entry = dict(self._load_registry().get(key) or {})

        if self.sort_ignore_prefix and prefix:
            sort_title = _strip_prefix(name, prefix)
            current = getattr(collection, 'titleSort', None) or ''
            # Plex's own sort title is the title; anything else that isn't
            # what this plugin set was chosen by the user.
            if current != sort_title and current in (name, '', entry.get('sort')):
                collection.editSortTitle(sort_title)
                entry['sort'] = sort_title
                self._record(key, entry)
                log_debug(f"Collection '{name}': sort title set to '{sort_title}'")

        if not self.details_enabled:
            return

        if studio.details:
            current = (getattr(collection, 'summary', None) or '').strip()
            if current == studio.details:
                if entry.get('summary') != studio.details:
                    # Already showing Stash's text (written before the record
                    # was kept, say): note it so later changes follow.
                    entry['summary'] = studio.details
                    self._record(key, entry)
            elif not current or current == entry.get('summary'):
                collection.editSummary(studio.details)
                entry['summary'] = studio.details
                self._record(key, entry)
                log_debug(f"Collection '{name}': summary set from Stash")

        if self._set_poster(collection, name, studio, prefix, entry):
            self._record(key, entry)

    @staticmethod
    def _selected_poster(collection) -> str:
        """The key of the poster Plex shows for the collection.

        'default://' is Plex's tiled poster; uploads are 'upload://posters/<hash>'.
        The collection's thumb URL can't be used to recognise a poster: Plex
        changes it whenever items are added to the collection.
        """
        thumb = getattr(collection, 'thumb', None)
        if not isinstance(thumb, str) or not thumb or '/composite/' in thumb:
            return 'default://'
        for poster in collection.posters():
            if getattr(poster, 'selected', False):
                key = getattr(poster, 'ratingKey', None)
                return key if isinstance(key, str) else ''
        return ''

    def _set_poster(self, collection, name: str, studio: StudioInfo, prefix: str, entry: dict) -> bool:
        """Upload a poster if the collection's current one is ours to replace."""
        if not collection_art.available():
            return False
        source = self._poster_source(studio)
        if source is None:
            return False

        selected = self._selected_poster(collection)
        plex_default = selected == 'default://'
        ours = bool(entry.get('poster')) and entry.get('poster') == selected
        if not plex_default and not (ours and entry.get('source') != source):
            log_trace(f"Collection '{name}': keeping its current poster")
            return False

        poster, made_from = None, ''
        if studio.has_logo:
            logo = self.fetch_image(studio.image_url)
            if not logo:
                # Probably passing (Stash busy, say): try again next run
                # rather than settle for a name card.
                log_debug(f"Collection '{name}': studio logo could not be fetched, trying again next run")
                return False
            poster, made_from = collection_art.logo_poster(logo, name), 'studio logo'
            if poster is None:
                log_debug(f"Collection '{name}': studio logo can't be read (SVG?)")
        if poster is None and self.text_posters:
            poster, made_from = collection_art.text_card(_strip_prefix(name, prefix)), 'its name'
        if poster is None:
            return False

        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as f:
            f.write(poster)
            temp_path = f.name
        try:
            collection.uploadPoster(filepath=temp_path)
        finally:
            os.unlink(temp_path)
        try:
            collection.reload()
            entry['poster'] = self._selected_poster(collection)
        except Exception as e:
            log_debug(f"Collection '{name}': could not read back the uploaded poster: {e}")
            entry['poster'] = ''
        entry['source'] = source
        log_info(f"Collection '{name}': poster set from {made_from}")
        return True

    def _poster_source(self, studio: StudioInfo) -> Optional[str]:
        """A fingerprint of what the poster would be made from, or None for no poster."""
        if studio.has_logo:
            # Stash's image URL carries a ?t= timestamp that changes with the
            # image; the host part may vary between setups, so leave it out.
            what = 'logo:' + studio.image_url.split('/studio/', 1)[-1]
            if self.text_posters:
                what += ':text-fallback'
        elif self.text_posters:
            what = 'text'
        else:
            return None
        return hashlib.sha1(f"{_ART_VERSION}:{what}".encode(), usedforsecurity=False).hexdigest()

    # ----- tidying up -----

    def remove_if_empty(self, plex_item, names: List[str]) -> None:
        """Delete collections this plugin dressed that no longer hold anything.

        Plex keeps empty collections around. Only collections the plugin has
        written to are considered, and only while what it wrote is still what
        they show: a poster, summary or sort title chosen by the user keeps
        the collection, so a user's own collection is never deleted.
        """
        if not names:
            return
        try:
            section = plex_item.section()
        except Exception as e:
            log_debug(f"Could not reach the Plex library to tidy collections: {e}")
            return
        section_key = _section_key(section)
        registry = self._load_registry()
        for name in names:
            key = self._key(section_key, name)
            entry = registry.get(key)
            if not entry:
                continue
            try:
                collection = section.collection(name)
                collection.reload()
                if getattr(collection, 'childCount', None) != 0:
                    continue
                if not self._still_ours(collection, entry):
                    log_debug(f"Collection '{name}' is empty but has your changes; keeping it")
                    continue
                collection.delete()
                log_info(f"Deleted empty collection '{name}'")
                self._record(key, None)
                self._dressed.discard(key)
                self._attempts.pop(key, None)
            except Exception as e:
                log_debug(f"Could not tidy collection '{name}': {e}")

    def _still_ours(self, collection, entry: dict) -> bool:
        """True if the collection shows nothing the user chose."""
        if self._selected_poster(collection) not in ('default://', entry.get('poster')):
            return False
        summary = (getattr(collection, 'summary', None) or '').strip()
        if summary and summary != entry.get('summary'):
            return False
        sort_title = getattr(collection, 'titleSort', None) or ''
        title = getattr(collection, 'title', None) or ''
        return sort_title in ('', title, entry.get('sort'))
