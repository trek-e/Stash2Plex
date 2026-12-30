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

When a check can't be made (Plex or a site doesn't answer), the performer is
left as is and tried again on a later sync: an upload is only the fallback
when every linked site has answered that it has no photo Plex can show.

Lookups are remembered in performer_photos.json in the plugin's data folder,
so each performer and photo is checked once in a while, not on every sync.
"""

import hashlib
import io
import json
import os
import re
import time
import urllib.request

from shared.http_safety import (
    safe_urlopen, read_limited, open_image_safe, DEFAULT_MAX_JSON_BYTES,
)
from typing import Callable, Optional
from urllib.parse import parse_qs, quote, urlencode, urlsplit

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

# A site that fails this many times in a row is skipped for the rest of the run.
SITE_FAILURE_LIMIT = 3

_CACHE_FILE = 'performer_photos.json'

_SCENE_PERFORMERS_QUERY = """
query ScenePerformers($id: ID!) {
    findScene(id: $id) {
        performers { id name disambiguation image_path stash_ids { endpoint stash_id } }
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


_STASH_PERFORMER_IMAGE_PATH = re.compile(r'/performer/\d+/image/?$', re.IGNORECASE)


def _is_stash_performer_url(url: Optional[str]) -> bool:
    """True for legacy Stash-hosted performer image URLs (e.g. Stashplexagent.bundle).

    Plex Media Server on the same host/LAN can sometimes fetch these via
    /photo/:/transcode (returning 200), but Plex clients cannot reliably load
    them (mixed content or unreachable Stash port) and they often embed a
    live Stash ``apikey`` in the query string.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if _STASH_PERFORMER_IMAGE_PATH.search(parts.path or ''):
        return True
    if parts.query:
        params = parse_qs(parts.query, keep_blank_values=True)
        if any(k.lower() == 'apikey' for k in params):
            return True
    return False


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
        img = open_image_safe(data)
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
        log_debug(f"Could not read performer photo: {type(e).__name__}")
        return None


def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                 'User-Agent': 'Stash2Plex', **headers})
    with safe_urlopen(req, timeout=timeout) as resp:
        return json.loads(read_limited(resp, DEFAULT_MAX_JSON_BYTES).decode())


def _format_performer_name(performer: dict, include_disambiguation: bool) -> str:
    """The performer's name, as 'Name (disambiguation)' when asked and one is set."""
    name = performer.get('name') or ''
    disambig = (performer.get('disambiguation') or '').strip()
    if include_disambiguation and disambig:
        return f"{name} ({disambig})"
    return name


def _self_urls(server) -> list:
    """Loopback addresses Plex may use for itself, the server's own port first."""
    urls = []
    try:
        parts = urlsplit(getattr(server, '_baseurl', None) or '')
        port = parts.port
        if parts.scheme in ('http', 'https') and port and (parts.scheme != 'http' or port != 32400):
            urls.append(f"{parts.scheme}://127.0.0.1:{port}")
    except (ValueError, TypeError, AttributeError):
        pass
    if PLEX_SELF_URL not in urls:
        urls.append(PLEX_SELF_URL)
    return urls


def _is_url_map(value) -> bool:
    return isinstance(value, dict)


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
        include_disambiguation: bool = False,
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
        self.include_disambiguation = bool(include_disambiguation)
        self.mode = mode if mode in MODES else 'auto'
        self._post_json = post_json
        self._clock = clock
        self._path = os.path.join(data_dir, _CACHE_FILE) if data_dir else None
        self._cache = self._load()
        self._dirty = False
        self._boxes: Optional[list] = None
        self._site_failures: dict = {}
        self._server_photos: Optional[dict] = None

    # --- cache -------------------------------------------------------------

    def _load(self) -> dict:
        cache = {'showable': {}, 'stashbox': {}, 'assigned': {}, 'uploads': []}
        if not self._path or not os.path.exists(self._path):
            return cache
        try:
            with open(self._path, encoding='utf-8') as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError('not an object')
            for k in ('showable', 'stashbox'):
                if isinstance(loaded.get(k), dict):
                    cache[k] = {
                        u: v for u, v in loaded[k].items()
                        if isinstance(v, dict) and (k != 'showable' or not _is_stash_performer_url(u))
                    }
            if isinstance(loaded.get('assigned'), dict):
                cache['assigned'] = {
                    p: u for p, u in loaded['assigned'].items()
                    if isinstance(u, str) and not _is_stash_performer_url(u)
                }
            if isinstance(loaded.get('uploads'), list):
                cache['uploads'] = [r for r in loaded['uploads'] if isinstance(r, str)]
        except Exception as e:
            log_debug(f"Starting a new {_CACHE_FILE}: {type(e).__name__}")
        return cache

    def save(self) -> None:
        if not self._path or not self._dirty:
            return
        now = self._clock()
        # Drop what has expired so the file doesn't grow forever.
        self._cache['showable'] = {
            u: v for u, v in self._cache['showable'].items()
            if not _is_stash_performer_url(u)
            and now - v.get('at', 0) < (SHOWABLE_TTL if v.get('ok') else NOT_SHOWABLE_TTL)}
        self._cache['assigned'] = {
            p: u for p, u in self._cache['assigned'].items()
            if not _is_stash_performer_url(u)}
        self._cache['stashbox'] = {
            k: v for k, v in self._cache['stashbox'].items()
            if now - v.get('at', 0) < (STASHBOX_TTL if v.get('url') else STASHBOX_EMPTY_TTL)}
        tmp = f"{self._path}.{os.getpid()}.tmp"
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self._cache, f)
            os.replace(tmp, self._path)
            self._dirty = False
        except OSError as e:
            log_debug(f"Could not save {_CACHE_FILE}: {type(e).__name__}")

    # --- Plex --------------------------------------------------------------

    def plex_can_show(self, server, url: Optional[str]) -> Optional[bool]:
        """Whether Plex's photo transcoder can load url (remembered for a while).

        None when Plex couldn't be asked: that is not remembered, and callers
        treat it as "don't know".
        """
        if not url or _is_stash_performer_url(url):
            return False
        now = self._clock()
        seen = self._cache['showable'].get(url)
        if seen and now - seen.get('at', 0) < (SHOWABLE_TTL if seen.get('ok') else NOT_SHOWABLE_TTL):
            return bool(seen.get('ok'))
        try:
            path = '/photo/:/transcode?' + urlencode({'url': url, 'width': 64, 'height': 64})
            # The token goes in a header: an error message quoting the
            # address must not carry it into the log.
            headers = server._headers() if hasattr(server, '_headers') else {}
            resp = server._session.get(server.url(path, includeToken=False), headers=headers, timeout=20)
        except Exception as e:
            log_debug(f"Plex photo check failed ({type(e).__name__}); trying again later")
            return None
        if resp.status_code >= 500:
            return None
        ok = resp.status_code == 200 and resp.headers.get('Content-Type', '').startswith('image/')
        self._cache['showable'][url] = {'ok': ok, 'at': now}
        self._dirty = True
        return ok

    def server_photo(self, server, name: str) -> Optional[str]:
        """The photo Plex already holds for a performer name, from any library.

        Plex keeps one photo per performer for the whole server; an item that
        doesn't list the performer yet can't show it, but the libraries'
        performer lists do. Read once per run.
        """
        if self._server_photos is None:
            photos = {}
            try:
                for section in server.query('/library/sections').findall('Directory'):
                    if section.get('type') not in ('movie', 'show'):
                        continue
                    for actor in server.query(f"/library/sections/{section.get('key')}/actor").findall('Directory'):
                        thumb = actor.get('thumb') or ''
                        if actor.get('title') and thumb.startswith(('http://', 'https://')):
                            photos.setdefault(actor.get('title').casefold(), thumb)
            except Exception as e:
                log_debug(f"Could not read Plex's performer lists ({type(e).__name__})")
                return None  # not remembered: try again for the next performer
            self._server_photos = photos
        return self._server_photos.get(name.casefold())

    def fill_known(self, server, names: list, current: dict) -> None:
        """Add to current the photos Plex already holds for names it lacks."""
        for name in names:
            key = name.casefold()
            if key not in current:
                known = self.server_photo(server, name)
                if known:
                    current[key] = known

    # --- stash-box ---------------------------------------------------------

    def invalidate_assigned(self, name: str, pid: Optional[str] = None, url: Optional[str] = None) -> None:
        """Forget a photo address Plex didn't keep, so it is chosen afresh next time."""
        if pid is not None and url is None:
            url = self._cache['assigned'].get(str(pid))
        if pid is not None:
            self._cache['assigned'].pop(str(pid), None)
        if url:
            for k in [k for k, v in self._cache['assigned'].items() if v == url]:
                del self._cache['assigned'][k]
            self._cache['showable'].pop(url, None)
        if self._server_photos is not None:
            key = (name or '').casefold()
            if url is None or self._server_photos.get(key) == url:
                self._server_photos.pop(key, None)
        self._dirty = True
        self.save()

    def _stash_boxes(self) -> Optional[list]:
        """Stash's stash-box sites in its settings' order; None if Stash didn't answer."""
        if self._boxes is None:
            try:
                data = self.stash_graphql(_STASH_BOXES_QUERY, {})
            except Exception as e:
                log_debug(f"Could not read Stash's stash-box sites ({type(e).__name__})")
                return None  # not remembered: asked again for the next scene
            boxes = (((data or {}).get('configuration') or {}).get('general') or {}).get('stashBoxes') or []
            self._boxes = [b for b in boxes if isinstance(b, dict) and b.get('endpoint')]
        return self._boxes

    def _site_failed(self, box: dict, why: str, at_once: bool = False) -> None:
        ek = _endpoint_key(box['endpoint'])
        count = SITE_FAILURE_LIMIT if at_once else self._site_failures.get(ek, 0) + 1
        self._site_failures[ek] = count
        if count == SITE_FAILURE_LIMIT:
            log_warn(f"Skipping {box.get('name') or box['endpoint']} for performer photos for the rest "
                     f"of this run: {why}")

    def stashbox_photo(self, box: dict, stash_id: str) -> tuple:
        """(photo URL or None, answered) for a performer on a stash-box site.

        answered is False when the site couldn't be asked; nothing is
        remembered then.
        """
        endpoint = box['endpoint']
        ek = _endpoint_key(endpoint)
        key = f'{ek}|{stash_id}'
        now = self._clock()
        seen = self._cache['stashbox'].get(key)
        if seen and now - seen.get('at', 0) < (STASHBOX_TTL if seen.get('url') else STASHBOX_EMPTY_TTL):
            return seen.get('url'), True
        if self._site_failures.get(ek, 0) >= SITE_FAILURE_LIMIT:
            return None, False
        try:
            headers = {'ApiKey': box['api_key']} if box.get('api_key') else {}
            body = self._post_json(endpoint, {'query': _STASHBOX_PERFORMER_QUERY, 'variables': {'id': stash_id}},
                                   headers, 20)
        except Exception as e:
            self._site_failed(box, type(e).__name__)
            log_debug(f"{box.get('name') or endpoint} didn't answer a performer lookup ({type(e).__name__})")
            return None, False
        if not isinstance(body, dict) or (body.get('errors') and not body.get('data')):
            # Usually a refused or missing API key: no point asking again.
            message = ((body.get('errors') or [{}])[0].get('message') if isinstance(body, dict) else None)
            self._site_failed(box, message or 'unexpected answer', at_once=True)
            return None, False
        self._site_failures[ek] = 0
        performer = (body.get('data') or {}).get('findPerformer') or {}
        images = performer.get('images') or []
        url = next((i.get('url') for i in images if isinstance(i, dict) and i.get('url')), None)
        self._cache['stashbox'][key] = {'url': url, 'at': now}
        self._dirty = True
        return url, True

    # --- choosing ----------------------------------------------------------

    def _scene_performers(self, scene_id) -> list:
        data = self.stash_graphql(_SCENE_PERFORMERS_QUERY, {'id': str(scene_id)})
        scene = (data or {}).get('findScene') or {}
        return [p for p in scene.get('performers') or [] if isinstance(p, dict) and p.get('name')]

    def _from_stash_box(self, server, performer: dict) -> tuple:
        """(photo URL or None, settled); settled is False if any check couldn't be made."""
        linked = {}
        for s in performer.get('stash_ids') or []:
            if isinstance(s, dict) and s.get('endpoint') and s.get('stash_id'):
                linked.setdefault(_endpoint_key(s['endpoint']), s['stash_id'])
        if not linked:
            return None, True
        boxes = self._stash_boxes()
        if boxes is None:
            return None, False
        settled = True
        for box in boxes:
            stash_id = linked.get(_endpoint_key(box['endpoint']))
            if not stash_id:
                continue
            url, answered = self.stashbox_photo(box, stash_id)
            if not answered:
                if self._site_failures.get(_endpoint_key(box['endpoint']), 0) >= SITE_FAILURE_LIMIT:
                    log_info(f"{box.get('name') or box['endpoint']} is being skipped; "
                             f"'auto' mode falls back to the Stash photo upload")
                else:
                    settled = False
                continue
            if url:
                can_show = self.plex_can_show(server, url)
                if can_show:
                    return url, True
                if can_show is None:
                    settled = False
        return None, settled

    @staticmethod
    def _from_box_fallback_note(performer: dict) -> bool:
        return bool(performer.get('stash_ids'))

    def _upload(self, plex_item, performer: dict) -> Optional[str]:
        """Upload the performer's Stash photo to plex_item; Plex's address for it."""
        image_path = performer.get('image_path')
        if _is_stash_default_image(image_path):
            return None
        photo = prepare_photo(self.fetch_stash_image(image_path) or b'')
        if not photo:
            log_warn(f"Not uploading a photo of {performer['name']}: Stash's image couldn't be read "
                     f"(Pillow missing for WebP, or not an image)")
            return None
        ours = set(self._cache['uploads'])
        posters = list(plex_item.posters())
        selected = next((p for p in posters if getattr(p, 'selected', False)), None)
        if selected is not None and getattr(selected, 'ratingKey', None) in ours:
            # An earlier upload's swap back failed and a performer photo is
            # still the scene's poster: put a real poster back first.
            restore = next((p for p in posters if getattr(p, 'ratingKey', None) not in ours), None)
            if restore is None:
                log_warn(f"Not uploading a photo of {performer['name']}: the scene has no poster of its own")
                return None
            plex_item.setPoster(restore)
            log_info("Put the scene's poster back in place of a performer photo")
            selected = restore
        if selected is None:
            # Uploading would make the photo the scene's poster, with nothing
            # to put back.
            log_info(f"Not uploading a photo of {performer['name']}: no poster selected on the scene")
            return None
        ref = 'upload://posters/' + hashlib.sha1(photo, usedforsecurity=False).hexdigest()
        if ref not in ours:
            # Remembered before uploading, so a failure half way can be repaired.
            self._cache['uploads'].append(ref)
            self._dirty = True
            self.save()
        if not any(getattr(p, 'ratingKey', None) == ref for p in posters):
            plex_item.uploadPoster(filepath=io.BytesIO(photo))
            # An upload becomes the selected poster: put the scene's own back.
            try:
                plex_item.setPoster(selected)
            except Exception:
                plex_item.setPoster(selected)  # once more; a second failure is reported
        server = plex_item._server
        path = f"/library/metadata/{plex_item.ratingKey}/file?url={quote(ref, safe='')}"
        for base in _self_urls(server):
            url = base + path
            if self.plex_can_show(server, url):
                return url
            self._cache['showable'].pop(url, None)
        log_warn(f"Plex couldn't show the uploaded photo of {performer['name']} (tried "
                 f"{', '.join(_self_urls(server))}); not using it")
        return None

    def choose(self, plex_item, scene_id, names: list, current: dict, canon: Callable[[str], str]) -> dict:
        """New photos for the performers that need one.

        Args:
            plex_item: The scene in Plex.
            scene_id: The scene's Stash ID.
            names: The performer names being written to Plex.
            current: Photo addresses Plex has now, by casefolded name. Names
                missing from it are looked up across Plex's libraries, and
                what is found is added to it, so the caller can send it back.
            canon: Turns a Stash performer name into the form in names.

        Returns:
            {name: photo address} for performers whose photo should change.
        """
        if self.mode == 'off' or scene_id is None or not names:
            return {}
        server = plex_item._server
        self.fill_known(server, names, current)
        needed = []
        for name in names:
            if self.plex_can_show(server, current.get(name.casefold())) is False:
                needed.append(name)
        if not needed:
            self.save()
            return {}
        by_name = {}
        for p in self._scene_performers(scene_id):
            by_name.setdefault(canon(_format_performer_name(p, self.include_disambiguation)).casefold(), p)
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
            settled = True
            if url is None:
                url, settled = self._from_stash_box(server, performer)
            if url is None and self.mode == 'auto':
                if self._from_box_fallback_note(performer):
                    log_info(f"No stash-box photo for {name}: falling back to uploading the Stash photo")
                if not settled:
                    log_info(f"Photo for {name} left for a later sync: a site or Plex didn't answer")
                    continue
                url = self._upload(plex_item, performer)
            if url is None:
                log_info(f"No photo Plex can show for {name}")
                continue
            if url != self._cache['assigned'].get(pid):
                self._cache['assigned'][pid] = url
                self._dirty = True
            if url != current.get(name.casefold()):
                chosen[name] = url
                if self._server_photos is not None:
                    self._server_photos[name.casefold()] = url
        self.save()
        return chosen
