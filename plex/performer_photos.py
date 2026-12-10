"""
Performer photos that Plex can actually show.

Plex shows a performer's photo by fetching the address stored with the
performer, and it refuses addresses on the local network. A photo pointing at
Stash (http://192.168.x.x:9999/performer/1/image) is stored, but never shown.

So a performer's photo is set from, in order:

1. Their photo on a stash-box site (StashDB, FansDB, JAVStash, ThePornDB...)
   they are linked to in Stash. These are public addresses Plex can fetch.
   Sites are tried in the order they are listed in Stash's settings.
2. In 'auto' mode, their photo from Stash, uploaded into Plex. Plex has no
   upload for performers, so it is uploaded as an extra poster of the scene
   being synced (the scene's own poster stays selected) and the performer's
   photo points at Plex's own copy: http://127.0.0.1:32400/library/metadata/
   <scene>/file?url=upload://posters/<hash>. Plex reads that from its own
   storage. If that scene is ever removed from Plex, the photo goes with it,
   and the next sync of another scene with the performer puts it back.

Before a photo is used, Plex is asked to show it (its photo transcoder), so an
address Plex can't fetch is never stored. A performer whose photo Plex can
already show is left alone. Plex keeps one photo per performer name for the
whole server, so setting it through one scene sets it everywhere.

Lookups are remembered in performer_photos.json in the plugin's data folder,
so each performer and photo is checked once in a while, not on every sync.
"""

import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable, Optional
from urllib.parse import quote, urlencode

from shared.log import create_logger
log_trace, log_debug, log_info, log_warn, log_error = create_logger("PerformerPhotos")

MODES = ('auto', 'stash-box', 'off')

# Plex's own address, as Plex sees it. Plex accepts only http(s) addresses for
# a performer photo, and treats this one as local, so it reads the file from
# its own storage instead of fetching it.
PLEX_SELF_URL = 'http://127.0.0.1:32400'

PHOTO_BOX = (600, 900)

_DAY = 24 * 3600
SHOWABLE_TTL = 7 * _DAY        # Plex could show it; check again after a week
NOT_SHOWABLE_TTL = 1 * _DAY    # Plex couldn't; try again tomorrow
STASHBOX_TTL = 30 * _DAY       # a stash-box site's photo for a performer
STASHBOX_EMPTY_TTL = 7 * _DAY  # the site had no photo (or no such performer)

_CACHE_FILE = 'performer_photos.json'

_SCENE_PERFORMERS_QUERY = """
query ScenePerformers($id: ID!) {
    findScene(id: $id) {
        performers { id name image_path stash_ids { endpoint stash_id } }
    }
}
"""

_STASH_BOXES_QUERY = '{ configuration { general { stashBoxes { endpoint api_key name } } } }'

_STASHBOX_PERFORMER_QUERY = 'query ($id: ID!) { findPerformer(id: $id) { images { url } } }'


def _endpoint_key(endpoint: str) -> str:
    return (endpoint or '').strip().rstrip('/').lower()


def _is_stash_default_image(image_path: Optional[str]) -> bool:
    """Stash serves a silhouette for performers without a photo, marked default=true."""
    return not image_path or 'default=true' in image_path


def prepare_photo(data: bytes) -> Optional[bytes]:
    """A JPEG no bigger than PHOTO_BOX, or None if the bytes aren't a usable image.

    Without Pillow, JPEG and PNG are passed through as they are and anything
    else is refused.
    """
    if not data:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        if data[:3] == b'\xff\xd8\xff' or data[:8] == b'\x89PNG\r\n\x1a\n':
            return data
        return None
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGBA')
            flat = Image.new('RGB', img.size, 'black')
            flat.paste(img, mask=img.split()[-1])
            img = flat
        else:
            img = img.convert('RGB')
        img.thumbnail(PHOTO_BOX)
        out = io.BytesIO()
        img.save(out, 'JPEG', quality=90)
        return out.getvalue()
    except Exception as e:
        log_debug(f"Could not read performer photo: {e}")
        return None


def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                 'User-Agent': 'Stash2Plex', **headers})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


class PerformerPhotos:
    """Picks, and if need be uploads, performer photos for the scenes being synced."""

    def __init__(
        self,
        stash_graphql: Callable[[str, dict], dict],
        fetch_stash_image: Callable[[str], Optional[bytes]],
        data_dir: Optional[str] = None,
        mode: str = 'auto',
        post_json: Callable[..., dict] = _post_json,
        clock: Callable[[], float] = time.time,
    ):
        """
        Args:
            stash_graphql: Runs a query against Stash, returning its 'data'.
            fetch_stash_image: Downloads an image from Stash (bytes or None).
            data_dir: Where performer_photos.json is kept; None keeps nothing.
            mode: 'auto' (stash-box, then upload), 'stash-box' (no uploads) or 'off'.
        """
        self.stash_graphql = stash_graphql
        self.fetch_stash_image = fetch_stash_image
        self.mode = mode if mode in MODES else 'auto'
        self._post_json = post_json
        self._clock = clock
        self._path = os.path.join(data_dir, _CACHE_FILE) if data_dir else None
        self._cache = self._load()
        self._dirty = False
        self._boxes: Optional[list] = None
        self._down_endpoints: set = set()

    # --- cache -------------------------------------------------------------

    def _load(self) -> dict:
        cache = {'showable': {}, 'stashbox': {}, 'assigned': {}}
        if not self._path or not os.path.exists(self._path):
            return cache
        try:
            with open(self._path, encoding='utf-8') as f:
                loaded = json.load(f)
            for k in cache:
                if isinstance(loaded.get(k), dict):
                    cache[k] = loaded[k]
        except (OSError, ValueError) as e:
            log_debug(f"Starting a new {_CACHE_FILE}: {e}")
        return cache

    def save(self) -> None:
        if not self._path or not self._dirty:
            return
        now = self._clock()
        # Drop what has expired so the file doesn't grow forever.
        self._cache['showable'] = {
            u: v for u, v in self._cache['showable'].items()
            if now - v.get('at', 0) < (SHOWABLE_TTL if v.get('ok') else NOT_SHOWABLE_TTL)}
        self._cache['stashbox'] = {
            k: v for k, v in self._cache['stashbox'].items()
            if now - v.get('at', 0) < (STASHBOX_TTL if v.get('url') else STASHBOX_EMPTY_TTL)}
        tmp = self._path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self._cache, f)
            os.replace(tmp, self._path)
            self._dirty = False
        except OSError as e:
            log_debug(f"Could not save {_CACHE_FILE}: {e}")

    # --- Plex --------------------------------------------------------------

    def plex_can_show(self, server, url: str) -> bool:
        """Whether Plex's photo transcoder can load url (remembered for a while)."""
        if not url:
            return False
        now = self._clock()
        seen = self._cache['showable'].get(url)
        if seen and now - seen.get('at', 0) < (SHOWABLE_TTL if seen.get('ok') else NOT_SHOWABLE_TTL):
            return bool(seen.get('ok'))
        ok = False
        try:
            path = '/photo/:/transcode?' + urlencode({'url': url, 'width': 64, 'height': 64})
            resp = server._session.get(server.url(path, includeToken=True), timeout=20)
            ok = resp.status_code == 200 and resp.headers.get('Content-Type', '').startswith('image/')
        except Exception as e:
            log_debug(f"Plex photo check failed: {e}")
            return False  # not remembered: Plex itself may be the problem
        self._cache['showable'][url] = {'ok': ok, 'at': now}
        self._dirty = True
        return ok

    # --- stash-box ---------------------------------------------------------

    def _stash_boxes(self) -> list:
        """Stash's stash-box sites, in the order they are listed in its settings."""
        if self._boxes is None:
            try:
                data = self.stash_graphql(_STASH_BOXES_QUERY, {})
                boxes = (((data or {}).get('configuration') or {}).get('general') or {}).get('stashBoxes') or []
                self._boxes = [b for b in boxes if isinstance(b, dict) and b.get('endpoint')]
            except Exception as e:
                log_debug(f"Could not read Stash's stash-box sites: {e}")
                self._boxes = []
        return self._boxes

    def stashbox_photo(self, box: dict, stash_id: str) -> Optional[str]:
        """The first photo a stash-box site has for a performer, if any."""
        endpoint = box['endpoint']
        ek = _endpoint_key(endpoint)
        key = f'{ek}|{stash_id}'
        now = self._clock()
        seen = self._cache['stashbox'].get(key)
        if seen and now - seen.get('at', 0) < (STASHBOX_TTL if seen.get('url') else STASHBOX_EMPTY_TTL):
            return seen.get('url')
        if ek in self._down_endpoints:
            return None
        try:
            headers = {'ApiKey': box['api_key']} if box.get('api_key') else {}
            body = self._post_json(endpoint, {'query': _STASHBOX_PERFORMER_QUERY, 'variables': {'id': stash_id}},
                                   headers, 20)
        except Exception as e:
            # Unreachable, or refusing the key: skip this site for the rest of
            # the run rather than waiting on it for every performer.
            self._down_endpoints.add(ek)
            log_warn(f"Could not reach {box.get('name') or endpoint} for performer photos: {e}")
            return None
        if body.get('errors') and not body.get('data'):
            self._down_endpoints.add(ek)
            log_warn(f"{box.get('name') or endpoint} refused a performer lookup: {body['errors'][0].get('message')}")
            return None
        performer = (body.get('data') or {}).get('findPerformer') or {}
        images = performer.get('images') or []
        url = next((i.get('url') for i in images if isinstance(i, dict) and i.get('url')), None)
        self._cache['stashbox'][key] = {'url': url, 'at': now}
        self._dirty = True
        return url

    # --- choosing ----------------------------------------------------------

    def _scene_performers(self, scene_id) -> list:
        data = self.stash_graphql(_SCENE_PERFORMERS_QUERY, {'id': str(scene_id)})
        scene = (data or {}).get('findScene') or {}
        return [p for p in scene.get('performers') or [] if isinstance(p, dict) and p.get('name')]

    def _from_stash_box(self, server, performer: dict) -> Optional[str]:
        linked = {}
        for s in performer.get('stash_ids') or []:
            if isinstance(s, dict) and s.get('endpoint') and s.get('stash_id'):
                linked.setdefault(_endpoint_key(s['endpoint']), s['stash_id'])
        for box in self._stash_boxes():
            stash_id = linked.get(_endpoint_key(box['endpoint']))
            if not stash_id:
                continue
            url = self.stashbox_photo(box, stash_id)
            if url and self.plex_can_show(server, url):
                return url
        return None

    def _upload(self, plex_item, performer: dict) -> Optional[str]:
        """Upload the performer's Stash photo to plex_item; Plex's address for it."""
        image_path = performer.get('image_path')
        if _is_stash_default_image(image_path):
            return None
        photo = prepare_photo(self.fetch_stash_image(image_path) or b'')
        if not photo:
            return None
        posters = list(plex_item.posters())
        selected = next((p for p in posters if getattr(p, 'selected', False)), None)
        if selected is None:
            # Uploading would make the photo the scene's poster, with nothing
            # to put back.
            log_debug(f"Not uploading a photo of {performer['name']}: the scene has no poster selected")
            return None
        ref = 'upload://posters/' + hashlib.sha1(photo).hexdigest()
        if not any(getattr(p, 'ratingKey', None) == ref for p in posters):
            plex_item.uploadPoster(filepath=io.BytesIO(photo))
            # An upload becomes the selected poster: put the scene's own back.
            plex_item.setPoster(selected)
        return f"{PLEX_SELF_URL}/library/metadata/{plex_item.ratingKey}/file?url={quote(ref, safe='')}"

    def choose(self, plex_item, scene_id, names: list, current: dict, canon: Callable[[str], str]) -> dict:
        """New photos for the performers that need one.

        Args:
            plex_item: The scene in Plex.
            scene_id: The scene's Stash ID.
            names: The performer names being written to Plex.
            current: Photo addresses Plex has now, by casefolded name.
            canon: Turns a Stash performer name into the form in names.

        Returns:
            {name: photo address} for performers whose photo should change.
        """
        if self.mode == 'off' or scene_id is None or not names:
            return {}
        server = plex_item._server
        needed = [n for n in names if not self.plex_can_show(server, current.get(n.casefold()))]
        if not needed:
            return {}
        by_name = {}
        for p in self._scene_performers(scene_id):
            by_name.setdefault(canon(p['name']).casefold(), p)
        chosen = {}
        for name in needed:
            performer = by_name.get(name.casefold())
            if performer is None:
                continue
            pid = str(performer.get('id'))
            url = None
            # One photo per performer, wherever it was set: reuse it while
            # Plex can still show it.
            assigned = self._cache['assigned'].get(pid)
            if assigned and self.plex_can_show(server, assigned):
                url = assigned
            if url is None:
                url = self._from_stash_box(server, performer)
            if url is None and self.mode == 'auto':
                url = self._upload(plex_item, performer)
                if url:
                    self._cache['showable'][url] = {'ok': True, 'at': self._clock()}
            if url is None:
                log_debug(f"No photo Plex can show for {name}")
                continue
            if url != self._cache['assigned'].get(pid):
                self._cache['assigned'][pid] = url
                self._dirty = True
            if url != current.get(name.casefold()):
                chosen[name] = url
        self.save()
        return chosen
