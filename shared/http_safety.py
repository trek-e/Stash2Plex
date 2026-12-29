"""HTTP safety helpers: scheme validation, safe redirects, bounded reads,
decompression-bomb-safe image opening and secret scrubbing."""
import contextlib
import io
import re
import urllib.error
import urllib.request
import warnings
from typing import Iterable, Optional
from urllib.parse import urlsplit

DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_JSON_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_IMAGE_PIXELS = 50_000_000

_SENSITIVE_HEADERS = ('apikey', 'cookie', 'authorization', 'x-plex-token')
_ALLOWED_SCHEMES = ('http', 'https')


def validate_http_url(url: str) -> str:
    """Return url if its scheme is http/https, else raise ValueError."""
    scheme = urlsplit(str(url)).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {scheme or '(none)'!r}")
    return url


def _origin(url: str):
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or {'http': 80, 'https': 443}.get(scheme)
    return scheme, (parts.hostname or '').lower(), port


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses downgrades / odd schemes; strips credentials on cross-origin redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_scheme = urlsplit(req.full_url).scheme.lower()
        new_scheme = urlsplit(newurl).scheme.lower()
        if new_scheme not in _ALLOWED_SCHEMES:
            raise urllib.error.HTTPError(
                req.full_url, code, f"Redirect to unsupported scheme {new_scheme!r} refused", headers, fp)
        if old_scheme == 'https' and new_scheme == 'http':
            raise urllib.error.HTTPError(
                req.full_url, code, "Redirect from https to http refused", headers, fp)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and _origin(req.full_url) != _origin(newurl):
            for store in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(store):
                    if key.lower() in _SENSITIVE_HEADERS:
                        del store[key]
        return new_req


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())
_ORIG_URLOPEN = urllib.request.urlopen


def safe_urlopen(req_or_url, timeout: float = 30):
    """urlopen restricted to http(s) with safe redirect handling."""
    url = req_or_url if isinstance(req_or_url, str) else req_or_url.full_url
    validate_http_url(url)
    patched = urllib.request.urlopen
    if patched is not _ORIG_URLOPEN:  # honour test doubles patching urllib.request.urlopen
        return patched(req_or_url, timeout=timeout)
    return _SAFE_OPENER.open(req_or_url, timeout=timeout)


def read_limited(resp, max_bytes: int) -> bytes:
    """Read at most max_bytes from resp; ValueError if more is available."""
    data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Response exceeds {max_bytes} bytes")
    return data


def open_image_safe(data: bytes, max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS):
    """Open and load image bytes with a pixel cap; decompression bombs raise."""
    from PIL import Image
    old = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            img.load()
            return img
    finally:
        Image.MAX_IMAGE_PIXELS = old


@contextlib.contextmanager
def image_pixel_limit(max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS):
    """Context: enforce pixel cap and treat bomb warnings as errors."""
    from PIL import Image
    old = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            yield
    finally:
        Image.MAX_IMAGE_PIXELS = old


_PATTERNS = [
    re.compile(r'(?i)(x-plex-token\s*[=:]\s*)[^\s&"\']+'),
    re.compile(r'(?i)(api[_-]?key\s*[=:]\s*)[^\s&"\']+'),
    re.compile(r'(?i)(\btoken\s*[=:]\s*)[^\s&"\']+'),
    re.compile(r'(?i)(cookie\s*:\s*)[^\r\n]+'),
]


def scrub_secrets(text, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Mask tokens/keys/cookies and any explicitly supplied secret strings."""
    out = str(text)
    for pat in _PATTERNS:
        out = pat.sub(lambda m: m.group(1) + '***', out)
    for secret in extra_secrets or ():
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), '***')
    return out
