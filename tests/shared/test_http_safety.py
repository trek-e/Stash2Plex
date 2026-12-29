import io
import urllib.request
from unittest.mock import patch

import pytest

from shared import http_safety as hs


def test_validate_http_url():
    assert hs.validate_http_url("https://a/b") == "https://a/b"
    for bad in ("file:///etc/passwd", "ftp://x", "gopher://x", "/rel"):
        with pytest.raises(ValueError):
            hs.validate_http_url(bad)


def test_safe_urlopen_rejects_file_scheme():
    with pytest.raises(ValueError):
        hs.safe_urlopen("file:///etc/passwd")


def test_read_limited():
    assert hs.read_limited(io.BytesIO(b"abc"), 3) == b"abc"
    with pytest.raises(ValueError):
        hs.read_limited(io.BytesIO(b"abcd"), 3)


def _redirect(old, new, headers):
    req = urllib.request.Request(old, headers=headers)
    return hs._SafeRedirectHandler().redirect_request(req, io.BytesIO(), 302, "Found", {}, new)


HDRS = {"ApiKey": "k", "COOKIE": "c", "authorization": "a", "X-Plex-Token": "t", "Accept": "x"}


def test_redirect_downgrade_rejected():
    with pytest.raises(Exception):
        _redirect("https://a/x", "http://a/y", HDRS)


def test_redirect_bad_scheme_rejected():
    with pytest.raises(Exception):
        _redirect("http://a/x", "file:///etc/passwd", HDRS)


def test_redirect_cross_host_strips_secrets():
    new = _redirect("https://a/x", "https://b/y", HDRS)
    assert [k.lower() for k in new.headers] == ["accept"]


def test_redirect_same_origin_keeps_secrets():
    new = _redirect("https://a/x", "https://a/y", HDRS)
    assert "apikey" in {k.lower() for k in new.headers}


def test_redirect_port_change_strips():
    new = _redirect("http://a:80/x", "http://a:8080/y", HDRS)
    assert "apikey" not in {k.lower() for k in new.headers}


def test_scrub_secrets():
    out = hs.scrub_secrets("GET /x?X-Plex-Token=abc123&apikey=zzz9 token=qq77 Cookie: sid=1\nhello supersecret",
                           ["supersecret"])
    for s in ("abc123", "zzz9", "qq77", "sid=1", "supersecret"):
        assert s not in out
    assert "hello" in out


def test_open_image_safe_ok_and_bomb():
    PIL = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    PIL.new("RGB", (10, 10)).save(buf, "PNG")
    assert hs.open_image_safe(buf.getvalue()).size == (10, 10)
    big = io.BytesIO()
    PIL.new("RGB", (100, 100)).save(big, "PNG")
    with pytest.raises(Exception):
        hs.open_image_safe(big.getvalue(), max_pixels=100)
    assert PIL.MAX_IMAGE_PIXELS != 100


def test_patched_urlopen_honoured():
    with patch("urllib.request.urlopen", return_value="R") as m:
        assert hs.safe_urlopen("http://x", timeout=3) == "R"
        m.assert_called_once()
