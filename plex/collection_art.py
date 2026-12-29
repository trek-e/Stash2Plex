"""
Poster images built from Stash artwork.

Plex shows posters at 2:3. Stash gives landscape screenshots and studio logos
of any shape, which Plex crops to fill the frame. The helpers here make 2:3
JPEGs instead:

- fit_poster: the whole screenshot over a blurred, darkened copy of itself.
- logo_poster: a studio logo centred on a solid card.
- text_card: a name written on a solid card, for studios without a usable logo.

Pillow is an optional dependency. When it cannot be imported, available()
returns False and callers fall back to the unmodified image (or no poster).
Every builder returns None when it can't make an image (unreadable input such
as an SVG logo, no font with the name's letters, an image too large to
decode), and never raises.
"""

import hashlib
import io
from typing import Optional

Image = ImageDraw = ImageFilter = ImageFont = ImageOps = None
_PIL_ERROR: Optional[str] = 'not loaded'


def refresh() -> bool:
    """Import Pillow, if that hasn't worked yet; True once it is available.

    Called at import, and again after Pillow is installed while running.
    """
    global Image, ImageDraw, ImageFilter, ImageFont, ImageOps, _PIL_ERROR
    if _PIL_ERROR is None:
        return True
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps  # noqa: F811
        _PIL_ERROR = None
    except ImportError as e:  # pragma: no cover - exercised only without Pillow
        _PIL_ERROR = str(e)
    return _PIL_ERROR is None


refresh()

from shared.log import create_logger

log_trace, log_debug, log_info, log_warn, log_error = create_logger("Art")

POSTER_SIZE = (1000, 1500)

# Fit posters' backdrop blur, in poster pixels, and how much smaller the
# backdrop is drawn before it is blurred.
_BLUR_RADIUS = 40
_BLUR_SCALE = 4

# Dark, muted backgrounds that white text and most logos read well on.
_PALETTE = (
    '#1f3a5f', '#3d2c5e', '#5e2c3d', '#2c5e4a',
    '#5e4a2c', '#2c4f5e', '#4a2c5e', '#5e2c2c',
)

# Fonts tried, in order, after Pillow's bundled one (which has only basic
# Latin letters). Pillow looks these names up in the system font folders.
_SYSTEM_FONTS = (
    'DejaVuSans-Bold.ttf', 'DejaVuSans.ttf',
    'NotoSans-Bold.ttf', 'NotoSans-Regular.ttf',
    'LiberationSans-Bold.ttf', 'LiberationSans-Regular.ttf',
    'arialbd.ttf', 'Arial Bold.ttf', 'arial.ttf', 'Arial.ttf',
    'NotoSansCJK-Bold.ttc', 'NotoSansCJK-Regular.ttc',
    'DroidSansFallbackFull.ttf', 'DroidSansFallback.ttf',
)


def available() -> bool:
    """True when Pillow is installed and posters can be built."""
    return _PIL_ERROR is None


def card_colour(name: str) -> str:
    """A background colour that stays the same for the same name."""
    digest = hashlib.md5(name.casefold().encode('utf-8'), usedforsecurity=False).hexdigest()
    return _PALETTE[int(digest, 16) % len(_PALETTE)]


def _to_jpeg(img) -> bytes:
    buf = io.BytesIO()
    img.convert('RGB').save(buf, 'JPEG', quality=90)
    return buf.getvalue()


def _open(data: bytes, size=POSTER_SIZE):
    """Decode image bytes upright, or None if Pillow can't read them (SVG, HTML, junk)."""
    if not available() or not data:
        return None
    try:
        from shared.http_safety import image_pixel_limit
        # Large JPEGs decode at reduced size: nothing much bigger than the
        # poster is needed, and full decodes of huge photos cost a lot of memory.
        with image_pixel_limit():
            img = Image.open(io.BytesIO(data))
            img.draft('RGB', (size[0] * 2, size[1] * 2))
            img.load()
        return ImageOps.exif_transpose(img)
    except Exception:
        return None


def _scaled(img, box, max_scale: Optional[float] = None):
    """img resized to fit inside box, keeping its shape (enlarged at most max_scale times)."""
    scale = min(box[0] / img.width, box[1] / img.height)
    if max_scale is not None:
        scale = min(scale, max_scale)
    return img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)


# How much of fit_poster's blurred backdrop shows, in percent: 0 is black, 100
# is the blurred screenshot at full brightness.
DEFAULT_BACKDROP_VISIBILITY = 25


def fit_poster(data: bytes, size=POSTER_SIZE,
               visibility: float = DEFAULT_BACKDROP_VISIBILITY) -> Optional[bytes]:
    """The whole image centred on a blurred, darkened copy of itself.

    visibility is the backdrop's brightness in percent (0 black, 100 as bright
    as the screenshot).
    """
    shot = _open(data, size)
    if shot is None:
        return None
    try:
        shot = shot.convert('RGB')
        # The backdrop is blurred at a quarter of the size and scaled up:
        # the same look (it is heavily blurred and darkened anyway) for a
        # fraction of the work.
        small = (max(1, size[0] // _BLUR_SCALE), max(1, size[1] // _BLUR_SCALE))
        bg = ImageOps.fit(shot, small, Image.BILINEAR) \
            .filter(ImageFilter.GaussianBlur(_BLUR_RADIUS / _BLUR_SCALE)) \
            .resize(size, Image.BICUBIC)
        visibility = min(100.0, max(0.0, float(visibility)))
        bg = Image.blend(Image.new('RGB', size, 'black'), bg, visibility / 100)
        # Scale the screenshot to the poster's width (or height, if it's
        # tall), enlarging small screenshots too, so it never sits as a
        # postage stamp.
        fg = _scaled(shot, size)
        bg.paste(fg, ((size[0] - fg.width) // 2, (size[1] - fg.height) // 2))
        return _to_jpeg(bg)
    except Exception as e:
        log_debug(f"Could not build fit poster: {e}")
        return None


def logo_poster(data: bytes, name: str, size=POSTER_SIZE, margin: int = 80) -> Optional[bytes]:
    """A logo scaled to fit inside the margins of a solid card."""
    logo = _open(data, size)
    if logo is None:
        return None
    try:
        # Shrink large logos to fit; enlarge small ones too, but not so far
        # that they turn to mush.
        logo = _scaled(logo.convert('RGBA'), (size[0] - 2 * margin, size[1] - 2 * margin), 3.0)
        canvas = Image.new('RGBA', size, card_colour(name))
        canvas.alpha_composite(logo, ((size[0] - logo.width) // 2, (size[1] - logo.height) // 2))
        return _to_jpeg(canvas)
    except Exception as e:
        log_debug(f"Could not build logo poster for '{name}': {e}")
        return None


def _font_sources():
    """Functions that give a scalable font at a point size, best first."""
    def bundled(pt):
        # Pillow >= 10.1 bundles a scalable font when FreeType is present.
        font = ImageFont.load_default(size=pt)
        if not isinstance(font, ImageFont.FreeTypeFont):
            raise OSError('no scalable bundled font')
        return font
    yield bundled
    for filename in _SYSTEM_FONTS:
        yield lambda pt, filename=filename: ImageFont.truetype(filename, pt)


def _covers(font, text: str) -> bool:
    """True if font has a real glyph for every visible character of text."""
    def render(ch):
        img = Image.new('L', (64, 64))
        ImageDraw.Draw(img).text((8, 8), ch, font=font, fill=255)
        return img
    missing = render('￿').tobytes()
    for ch in set(text):
        if ch.isspace():
            continue
        img = render(ch)
        if img.getbbox() is None or img.tobytes() == missing:
            return False
    return True


def _font_for(text: str):
    """A function giving a font at pt points that can draw text, or None."""
    for source in _font_sources():
        try:
            probe = source(32)
        except Exception:
            continue
        if _covers(probe, text):
            return source
    return None


def _wrap(draw, text: str, font, max_w: float, break_words: bool = False) -> list:
    """Break text into lines no wider than max_w pixels.

    Breaks between words. With break_words, a word too wide for a line on its
    own is broken between letters; otherwise it gets a line of its own.
    """
    def fits(s):
        return draw.textlength(s, font=font) <= max_w

    lines, line = [], ''
    for word in text.split():
        while break_words and len(word) > 1 and not fits(word):
            cut = 1
            while cut < len(word) - 1 and fits(word[:cut + 1]):
                cut += 1
            if line:
                lines.append(line)
                line = ''
            lines.append(word[:cut])
            word = word[cut:]
        trial = f'{line} {word}'.strip()
        if not line or fits(trial):
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines or ['']


def text_card(name: str, size=POSTER_SIZE, margin: int = 90) -> Optional[bytes]:
    """The name in white on a solid card, wrapped and shrunk until it fits."""
    if not available() or not name or not name.strip():
        return None
    try:
        source = _font_for(name)
        if source is None:
            log_info(f"No installed font has every letter of '{name[:60]}'; no name poster made")
            return None
        img = Image.new('RGB', size, card_colour(name))
        draw = ImageDraw.Draw(img)
        max_w, max_h = size[0] - 2 * margin, size[1] - 2 * margin

        def layout(break_words):
            """The largest size at which the name fits (or the smallest tried)."""
            chosen = None
            for pt in range(220, 29, -6):
                font = source(pt)
                block = '\n'.join(_wrap(draw, name, font, max_w, break_words))
                spacing = pt // 5
                bbox = draw.multiline_textbbox((0, 0), block, font=font, spacing=spacing, align='center')
                chosen = (font, block, spacing, bbox)
                if bbox[2] - bbox[0] <= max_w and bbox[3] - bbox[1] <= max_h:
                    return chosen, True
            return chosen, False

        # Shrink before breaking words; break them only when nothing fits.
        chosen, fitted = layout(False)
        if not fitted:
            chosen, fitted = layout(True)
        font, block, spacing, bbox = chosen
        if bbox[2] - bbox[0] > size[0] or bbox[3] - bbox[1] > size[1]:
            log_info(f"Name '{name[:60]}' is too long for a poster; no name poster made")
            return None
        x = (size[0] - (bbox[2] - bbox[0])) / 2 - bbox[0]
        y = (size[1] - (bbox[3] - bbox[1])) / 2 - bbox[1]
        draw.multiline_text((x, y), block, font=font, fill='white', spacing=spacing, align='center')
        return _to_jpeg(img)
    except Exception as e:
        log_debug(f"Could not build name poster for '{name[:60]}': {e}")
        return None
