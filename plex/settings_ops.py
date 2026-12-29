"""
Operations behind the settings window (ui/stash2plex-settings.js).

The window calls these through Stash's runPluginOperation mutation with
``{"settings_op": "<name>", ...}``. They run where Stash runs, so a Plex
address that works here is one the sync worker can reach too (which the
browser showing the window may not be able to).

Each operation takes the mutation's args and returns JSON-ready data, or
raises SettingsOpError with a message meant for the window. Nothing here
changes settings: the window saves what the user picks through Stash.
"""

import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("Settings")

# Settings whose value is one of a fixed set, for drop-downs in the window.
CHOICES = {
    'reconcile_interval': ['never', 'hourly', 'daily', 'weekly'],
    'reconcile_scope': ['all', '24h', '7days'],
    'poster_style': ['fit', 'crop'],
    'performer_photos': ['auto', 'stash-box', 'off'],
}

_PLEX_HEADERS = {'Accept': 'application/json', 'X-Plex-Product': 'Stash2Plex'}

# Plex item types to sample when looking for file paths.
_SAMPLE_TYPES = {'movie': 1, 'show': 4}  # 4 = episode

_MAX_URLS = 12
_MAX_SAMPLE_LIBRARIES = 8
# Stash files with the same name to weigh against each other per Plex file.
_STASH_CANDIDATES = 50


class SettingsOpError(Exception):
    """A failure to show in the settings window as it is."""


_BLOCKED_HOSTS = {'169.254.169.254', 'metadata.google.internal', 'fd00:ec2::254'}
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024


def _normalize_url(url) -> str:
    url = str(url or '').strip().rstrip('/')
    if url and '://' not in url:
        url = f"http://{url}"
    return url


def _check_url(url: str) -> None:
    """Only http(s), and never the cloud metadata endpoint."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme.lower() not in ('http', 'https'):
        raise SettingsOpError('Plex address must start with http:// or https://')
    host = (parts.hostname or '').lower()
    if not host:
        raise SettingsOpError('No Plex server address')
    if host in _BLOCKED_HOSTS:
        raise SettingsOpError('That address is not allowed')


def _describe(error: Exception) -> str:
    """A short reason for a failed request, without the library's noise."""
    import requests
    if isinstance(error, SettingsOpError):
        return str(error)
    if isinstance(error, requests.exceptions.SSLError):
        return 'certificate not accepted'
    if isinstance(error, requests.exceptions.Timeout):
        return 'timed out'
    if isinstance(error, requests.exceptions.ConnectionError):
        return 'could not connect'
    if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
        return f'HTTP {error.response.status_code}'
    return str(error)[:200]


def _plex_get(url: str, token: str, path: str, timeout: float, params: Optional[dict] = None) -> dict:
    import requests
    headers = dict(_PLEX_HEADERS)
    if token:
        headers['X-Plex-Token'] = token
    _check_url(url)
    response = requests.get(f"{url}{path}", headers=headers, params=params,
                            timeout=timeout, allow_redirects=False, stream=True)
    try:
        return _parse_plex_response(response)
    finally:
        close = getattr(response, 'close', None)
        if callable(close):
            close()


def _read_bounded_json(response):
    """Parse the JSON body, refusing bodies over _MAX_RESPONSE_BYTES."""
    import json
    import requests
    if not isinstance(response, requests.Response):
        return response.json()
    declared = response.headers.get('Content-Length')
    if declared and declared.isdigit() and int(declared) > _MAX_RESPONSE_BYTES:
        raise SettingsOpError('Plex answer too large')
    chunks, total = [], 0
    for chunk in response.iter_content(65536):
        total += len(chunk)
        if total > _MAX_RESPONSE_BYTES:
            raise SettingsOpError('Plex answer too large')
        chunks.append(chunk)
    return json.loads(b''.join(chunks).decode('utf-8', errors='replace'))


def _parse_plex_response(response) -> dict:
    if response.status_code == 401:
        raise SettingsOpError('Plex did not accept the token')
    response.raise_for_status()
    try:
        body = _read_bounded_json(response)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise SettingsOpError('not a Plex server (unexpected answer)')
    return body.get('MediaContainer') or {}


def _url_and_token(args: dict):
    url = _normalize_url(args.get('url'))
    token = str(args.get('token') or '').strip()
    if not url:
        raise SettingsOpError('No Plex server address')
    if not token:
        raise SettingsOpError('No Plex token')
    return url, token


# ----- operations -----

def schema(args: dict) -> dict:
    """Default values and choices for the settings, by the names Stash stores."""
    from pydantic import AliasChoices
    from validation.config import Stash2PlexConfig

    defaults = {}
    for name, field in Stash2PlexConfig.model_fields.items():
        if field.is_required():
            continue
        default = field.get_default(call_default_factory=True)
        names = [name]
        if isinstance(field.validation_alias, AliasChoices):
            names += [c for c in field.validation_alias.choices if isinstance(c, str)]
        for n in names:
            defaults[n] = default
    return {'defaults': defaults, 'choices': CHOICES}


def probe(args: dict) -> dict:
    """Try each address with the token, from Stash's side, in parallel."""
    urls: List[str] = []
    for url in args.get('urls') or [args.get('url')]:
        url = _normalize_url(url)
        if url and url not in urls:
            urls.append(url)
    if not urls:
        raise SettingsOpError('No Plex server address to try')
    urls = urls[:_MAX_URLS]
    token = str(args.get('token') or '').strip()
    timeout = min(max(float(args.get('timeout') or 5), 1), 15)

    def one(url):
        started = time.monotonic()
        try:
            info = _plex_get(url, token, '/', timeout)
            if not info.get('machineIdentifier'):
                return {'url': url, 'ok': False, 'error': 'not a Plex server'}
            return {
                'url': url, 'ok': True,
                'name': info.get('friendlyName'),
                'version': info.get('version'),
                'machine_id': info.get('machineIdentifier'),
                'ms': round((time.monotonic() - started) * 1000),
            }
        except Exception as e:
            return {'url': url, 'ok': False, 'error': _describe(e)}

    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        return {'results': list(pool.map(one, urls))}


def libraries(args: dict) -> dict:
    """The server's libraries, with their folders."""
    url, token = _url_and_token(args)
    try:
        sections = _plex_get(url, token, '/library/sections', 10).get('Directory') or []
    except Exception as e:
        raise SettingsOpError(f"Could not list libraries: {_describe(e)}")
    return {'libraries': [
        {
            'key': str(s.get('key')),
            'title': s.get('title'),
            'type': s.get('type'),
            'agent': s.get('agent'),
            'scanner': s.get('scanner'),
            'locations': [loc.get('path') for loc in s.get('Location') or [] if loc.get('path')],
        }
        for s in sections
    ]}


def detect_path_map(args: dict, stash_gql: Callable[..., dict]) -> dict:
    """Suggest plex_unmatched_path_map rules by finding Plex files in Stash.

    A few files are taken from each chosen library (spread through it), and
    Stash is asked for a scene file with the same name. Where Plex and Stash
    paths end the same way but start differently, the differing starts make
    a rule.
    """
    from shared_lib.prefix_path_map import suggest_prefix_mapping

    url, token = _url_and_token(args)
    wanted = {str(t).strip().casefold() for t in args.get('libraries') or [] if str(t).strip()}
    per_library = min(max(int(args.get('samples') or 3), 1), 10)

    try:
        sections = _plex_get(url, token, '/library/sections', 10).get('Directory') or []
    except Exception as e:
        raise SettingsOpError(f"Could not list libraries: {_describe(e)}")
    sections = [s for s in sections if s.get('type') in _SAMPLE_TYPES
                and (not wanted or str(s.get('title', '')).casefold() in wanted)]
    if not sections:
        raise SettingsOpError('No movie or TV libraries to look in')

    plex_files: List[str] = []
    for section in sections[:_MAX_SAMPLE_LIBRARIES]:
        plex_files += _sample_files(url, token, section, per_library)
    if not plex_files:
        raise SettingsOpError('The libraries have no files to look at')

    def find_in_stash(plex_file):
        """(plex file, Stash path or None, error or None, ambiguous)."""
        name = os.path.basename(plex_file.replace('\\', '/'))
        try:
            data = stash_gql(
                'query($f: SceneFilterType){ findScenes(scene_filter: $f,'
                f' filter: {{per_page: {_STASH_CANDIDATES}}}) {{ scenes {{ files {{ path }} }} }} }}',
                {'f': {'path': _exact_name_filter(name)}})
        except Exception as e:
            return plex_file, None, _describe(e), False
        candidates = []
        for scene in (data.get('findScenes') or {}).get('scenes') or []:
            for f in scene.get('files') or []:
                path = f.get('path') or ''
                if os.path.basename(path.replace('\\', '/')).casefold() == name.casefold():
                    candidates.append(path)
        if not candidates:
            return plex_file, None, None, False
        # The same name can be in several Stash folders: the file sharing
        # the longest tail of folders with Plex's is the likeliest. If two
        # share as much and would give different rules, it's unclear.
        scored = sorted(candidates, key=lambda c: _shared_tail(c, plex_file), reverse=True)
        best = scored[0]
        rivals = [c for c in scored[1:] if _shared_tail(c, plex_file) == _shared_tail(best, plex_file)]
        if any(suggest_prefix_mapping(c, plex_file) != suggest_prefix_mapping(best, plex_file) for c in rivals):
            return plex_file, best, None, True
        return plex_file, best, None, False

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(find_in_stash, plex_files))

    failures = [err for _, _, err, _ in found if err]
    if failures and len(failures) == len(found):
        raise SettingsOpError(f'Could not search Stash: {failures[0]}')
    if failures:
        log_warn(f"Stash lookup failed for {len(failures)} of {len(found)} files: {failures[0]}")

    rules: Counter = Counter()
    examples: Dict[str, dict] = {}
    same = not_in_stash = unclear = 0
    for plex_file, stash_file, error, ambiguous in found:
        if error:
            continue
        if stash_file is None:
            not_in_stash += 1
            continue
        if ambiguous:
            unclear += 1
            continue
        if stash_file.replace('\\', '/').casefold() == plex_file.replace('\\', '/').casefold():
            same += 1
            continue
        rule = suggest_prefix_mapping(stash_file, plex_file)
        if rule is None:
            unclear += 1
            continue
        rules[rule] += 1
        examples.setdefault(rule, {'plex': plex_file, 'stash': stash_file})

    return {
        'sampled': len(plex_files),
        'same': same,
        'not_in_stash': not_in_stash,
        'unclear': unclear,
        'lookup_failed': len(failures),
        'rules': [{'rule': r, 'count': n, 'example': examples[r]} for r, n in rules.most_common()],
    }


def _shared_tail(a: str, b: str) -> int:
    """How many trailing path parts two paths share, ignoring case and slash style."""
    pa = a.replace('\\', '/').casefold().split('/')
    pb = b.replace('\\', '/').casefold().split('/')
    n = 0
    while n < min(len(pa), len(pb)) and pa[-1 - n] == pb[-1 - n]:
        n += 1
    return n


def _exact_name_filter(name: str) -> dict:
    """A Stash path criterion for files with this exact name.

    Stash's INCLUDES splits its value into words and matches any of them, so a
    file name has to be quoted to be searched as one phrase. A name that
    itself contains a double quote can't be quoted; a regex (slower) does it.
    """
    if '"' not in name:
        return {'value': f'"{name}"', 'modifier': 'INCLUDES'}
    return {'value': f"(^|/){re.escape(name)}$", 'modifier': 'MATCHES_REGEX'}


def _sample_files(url: str, token: str, section: dict, count: int) -> List[str]:
    """File paths of up to count items spread through a library."""
    path = f"/library/sections/{section.get('key')}/all"
    kind = _SAMPLE_TYPES[section.get('type')]
    try:
        total = int(_plex_get(url, token, path, 15, {
            'type': kind, 'X-Plex-Container-Start': 0, 'X-Plex-Container-Size': 0,
        }).get('totalSize') or 0)
    except Exception as e:
        log_debug(f"Could not count items in {section.get('title')}: {e}")
        return []
    files = []
    for i in range(min(count, total)):
        start = i * total // min(count, total)
        try:
            items = _plex_get(url, token, path, 15, {
                'type': kind, 'X-Plex-Container-Start': start, 'X-Plex-Container-Size': 1,
            }).get('Metadata') or []
        except Exception as e:
            log_debug(f"Could not read items in {section.get('title')}: {e}")
            continue
        for item in items:
            parts = [p for m in item.get('Media') or [] for p in m.get('Part') or [] if p.get('file')]
            if parts:
                files.append(parts[0]['file'])
    return files


OPERATIONS = {
    'schema': schema,
    'probe': probe,
    'libraries': libraries,
    'detect_path_map': detect_path_map,
}


def run(op: str, args: dict, stash_gql: Optional[Callable[..., dict]] = None):
    """Run a settings window operation by name."""
    handler = OPERATIONS.get(op)
    if handler is None:
        raise SettingsOpError(f"Unknown settings operation: {op}")
    if handler is detect_path_map:
        if stash_gql is None:
            raise SettingsOpError('Stash connection details are missing')
        return handler(args, stash_gql)
    return handler(args)
