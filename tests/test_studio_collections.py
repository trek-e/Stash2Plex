"""Tests for studio/network collections, collection artwork and scene poster style."""

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from plex import collection_art
from worker import studio_collections
from worker.studio_collections import (
    REGISTRY_FILE,
    CollectionPlan,
    StashStudioLookup,
    StudioCollections,
    StudioInfo,
)


# =============================================================================
# Helpers
# =============================================================================

@pytest.fixture(autouse=True)
def _save_registry_every_time(monkeypatch):
    """Write collection_art.json on every change, so tests can read it."""
    monkeypatch.setattr(studio_collections, '_SAVE_INTERVAL_SECONDS', 0)


def png(width, height, colour=(200, 30, 30, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGBA', (width, height), colour).save(buf, 'PNG')
    return buf.getvalue()


def jpeg_size(data: bytes):
    img = Image.open(io.BytesIO(data))
    return img.format, img.size


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect/></svg>'

LOGO_URL = 'http://stash:9999/studio/7/image?t=111'
NEW_LOGO_URL = 'http://stash:9999/studio/7/image?t=222'
NO_LOGO_URL = 'http://stash:9999/studio/7/image?t=111&default=true'


def make_config(**overrides):
    values = dict(
        stash_url='http://stash:9999',
        stash_api_key='key',
        stash_session_cookie=None,
        collection_site_prefix='',
        collection_network=False,
        collection_network_prefix='',
        collection_details=True,
        collection_text_posters=False,
        collection_sort_ignore_prefix=False,
        preserve_plex_edits=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeLookup:
    """Stands in for StashStudioLookup."""

    def __init__(self, studios=None, error=None):
        self.studios = studios or {}
        self.error = error
        self.calls = []

    def lookup(self, name, scene_id=None):
        self.calls.append((name, scene_id))
        if self.error:
            raise self.error
        return self.studios.get(name)


COMPOSITE = '/library/collections/1/composite/1'


def _posters(selected_key):
    """What collection.posters() returns when selected_key is the poster shown."""
    if selected_key is None:
        return []
    return [SimpleNamespace(ratingKey='default://', selected=False),
            SimpleNamespace(ratingKey=selected_key, selected=True)]


def make_collection(title, thumb=COMPOSITE, summary='', title_sort=None,
                    child_count=3, poster=None):
    """A Plex collection; poster is the key of its selected uploaded poster."""
    coll = MagicMock()
    coll.title = title
    coll.thumb = thumb
    coll.posters.return_value = _posters(poster)
    coll.summary = summary
    coll.titleSort = title_sort or title
    coll.childCount = child_count
    return coll


def make_item(collections_by_name):
    """A Plex item whose library section finds collections by name."""
    item = MagicMock()
    section = MagicMock()

    def find(name):
        for key, coll in collections_by_name.items():
            if key.casefold() == name.casefold():
                return coll
        raise LookupError(f'no collection {name}')

    section.collection.side_effect = find
    section.key = 5
    item.section.return_value = section
    return item


def manager(tmp_path, studios=None, error=None, images=None, **config):
    images = images or {}
    fetch = MagicMock(side_effect=lambda url: images.get(url))
    return StudioCollections(
        make_config(**config), str(tmp_path), fetch, lookup=FakeLookup(studios, error))


VIXEN = StudioInfo(name='Vixen Media Group', details='The network.', image_url=LOGO_URL)
BLACKED = StudioInfo(name='Blacked', details='A site.', image_url=LOGO_URL, parent=VIXEN)


# =============================================================================
# plex/collection_art.py
# =============================================================================

class TestCollectionArt:

    def test_available_with_pillow(self):
        assert collection_art.available() is True

    def test_card_colour_is_stable_and_case_blind(self):
        assert collection_art.card_colour('Brazzers') == collection_art.card_colour('BRAZZERS')
        assert collection_art.card_colour('Brazzers').startswith('#')

    def test_fit_poster_is_portrait_jpeg(self):
        assert jpeg_size(collection_art.fit_poster(png(1920, 1080))) == ('JPEG', (1000, 1500))

    def test_fit_poster_keeps_the_whole_screenshot_visible(self):
        poster = Image.open(io.BytesIO(collection_art.fit_poster(png(1920, 1080, (255, 0, 0, 255)))))
        # Centre is the screenshot itself; the top edge is darkened backdrop.
        r, g, b = poster.getpixel((500, 750))
        assert r > 200 and g < 40
        assert poster.getpixel((500, 5))[0] < r

    @pytest.mark.parametrize('visibility, low, high', [
        (0, 0, 8), (25, 55, 75), (50, 115, 140), (100, 245, 255), (-10, 0, 8), (150, 245, 255),
    ])
    def test_fit_poster_backdrop_visibility(self, visibility, low, high):
        poster = Image.open(io.BytesIO(collection_art.fit_poster(
            png(1920, 1080, (255, 255, 255, 255)), visibility=visibility)))
        assert low <= poster.getpixel((500, 5))[0] <= high

    def test_fit_poster_backdrop_defaults_to_25_percent(self):
        poster = Image.open(io.BytesIO(collection_art.fit_poster(png(1920, 1080, (255, 255, 255, 255)))))
        assert 55 <= poster.getpixel((500, 5))[0] <= 75

    def test_fit_poster_enlarges_small_screenshots_to_full_width(self):
        poster = Image.open(io.BytesIO(collection_art.fit_poster(png(320, 180, (255, 0, 0, 255)))))
        assert poster.getpixel((5, 750))[0] > 200 and poster.getpixel((995, 750))[0] > 200

    def test_quick_backdrop_blur_looks_like_a_full_size_blur(self):
        from PIL import ImageChops, ImageFilter, ImageOps, ImageStat
        # A striped picture, so the blur has detail to smooth out.
        shot = Image.new('RGB', (1920, 1080))
        for x in range(0, 1920, 120):
            shot.paste((255, 200, 40) if (x // 120) % 2 else (20, 60, 220), (x, 0, x + 60, 1080))
        buf = io.BytesIO()
        shot.save(buf, 'PNG')
        poster = Image.open(io.BytesIO(collection_art.fit_poster(buf.getvalue(), visibility=100)))
        full = ImageOps.fit(shot, (1000, 1500)).filter(ImageFilter.GaussianBlur(40))
        # Compare the backdrop only (top band above the centred screenshot).
        band = (0, 0, 1000, 400)
        diff = ImageStat.Stat(ImageChops.difference(poster.crop(band), full.crop(band)))
        assert max(diff.mean) < 3

    def test_fit_poster_at_a_tiny_size(self):
        data = collection_art.fit_poster(png(1920, 1080), size=(3, 4))
        assert jpeg_size(data) == ('JPEG', (3, 4))

    def test_logo_poster_is_portrait_jpeg(self):
        assert jpeg_size(collection_art.logo_poster(png(600, 200), 'Site: X')) == ('JPEG', (1000, 1500))

    def test_logo_poster_enlarges_small_logos_at_most_three_times(self):
        poster = Image.open(io.BytesIO(collection_art.logo_poster(png(100, 50, (255, 255, 255, 255)), 'X')))
        whites = [x for x in range(1000) if poster.getpixel((x, 750)) == (255, 255, 255)]
        assert 280 <= len(whites) <= 310  # 300px, less resampled edges

    @pytest.mark.parametrize('data', [SVG, b'', b'not an image'])
    def test_unreadable_images_give_none(self, data):
        assert collection_art.logo_poster(data, 'X') is None
        assert collection_art.fit_poster(data) is None

    def test_text_card_is_portrait_jpeg(self):
        assert jpeg_size(collection_art.text_card('Brazzers')) == ('JPEG', (1000, 1500))

    def test_text_card_wraps_long_names(self):
        assert jpeg_size(collection_art.text_card(
            'A Rather Long Studio Name That Has To Wrap Across Several Lines Nicely'))[1] == (1000, 1500)

    @pytest.mark.parametrize('name', ['', '   ', None])
    def test_text_card_needs_a_name(self, name):
        assert collection_art.text_card(name) is None

    def _draw_and_font(self, pt=40):
        from PIL import ImageDraw
        return ImageDraw.Draw(Image.new('RGB', (10, 10))), collection_art._font_for('abc')(pt)

    def test_wrap_breaks_at_pixel_width(self):
        draw, font = self._draw_and_font()
        lines = collection_art._wrap(draw, 'one two three four five six', font, 150)
        assert len(lines) > 1
        assert ' '.join(lines) == 'one two three four five six'

    def test_wrap_breaks_long_words_only_when_asked(self):
        draw, font = self._draw_and_font()
        word = 'x' * 60
        assert collection_art._wrap(draw, f'a {word} b', font, 200) == ['a', word, 'b']
        broken = collection_art._wrap(draw, word, font, 200, break_words=True)
        assert len(broken) > 1 and ''.join(broken) == word
        assert all(draw.textlength(line, font=font) <= 200 for line in broken)

    def test_long_single_word_stays_on_the_card(self):
        card = Image.open(io.BytesIO(collection_art.text_card('x' * 400))).convert('RGB')
        background = card.getpixel((0, 0))
        assert all(card.getpixel((x, 750)) == background for x in (0, 1, 998, 999))

    def test_short_names_shrink_rather_than_break(self):
        draw, font = self._draw_and_font(220)
        assert collection_art._wrap(draw, 'Ünïcödé', font, 820) == ['Ünïcödé']

    def test_bundled_font_is_used_for_plain_names(self):
        source = collection_art._font_for('Brazzers')
        assert source.__name__ == 'bundled'

    def test_accented_names_get_a_font_that_has_their_letters(self):
        source = collection_art._font_for('Ünïcödé Ştúdió')
        if source is None:
            pytest.skip('no system font with these letters installed')
        assert source.__name__ != 'bundled'
        assert collection_art._covers(source(32), 'Ünïcödé Ştúdió')

    def test_bundled_font_lacks_accented_letters(self):
        bundled = next(collection_art._font_sources())
        assert collection_art._covers(bundled(32), 'abc')
        assert not collection_art._covers(bundled(32), 'é')

    def test_no_font_with_the_letters_gives_no_card(self):
        with patch.object(collection_art, '_font_for', return_value=None), \
                patch.object(collection_art, 'log_info') as info:
            assert collection_art.text_card('Brazzers') is None
        assert 'No installed font' in info.call_args.args[0]

    def test_unusable_fonts_are_skipped(self):
        def broken(pt):
            raise OSError('missing')
        with patch.object(collection_art, '_font_sources', return_value=iter([broken])):
            assert collection_art._font_for('abc') is None

    def test_bundled_font_without_freetype_is_skipped(self):
        with patch.object(collection_art.ImageFont, 'load_default', return_value=object()):
            with pytest.raises(OSError):
                next(collection_art._font_sources())(32)

    def test_name_too_long_for_any_size_gives_no_card(self):
        with patch.object(collection_art, 'log_info') as info:
            assert collection_art.text_card('word ' * 2000) is None
        assert 'too long' in info.call_args.args[0]

    def test_builders_never_raise(self):
        logo = png(10, 10)
        with patch.object(collection_art.Image, 'new', side_effect=MemoryError()):
            assert collection_art.text_card('Brazzers') is None
            assert collection_art.logo_poster(logo, 'X') is None
            assert collection_art.fit_poster(logo) is None

    def test_exif_rotation_is_applied(self):
        img = Image.new('RGB', (400, 200), 'red')
        exif = img.getexif()
        exif[0x0112] = 6  # rotate 90 degrees
        buf = io.BytesIO()
        img.save(buf, 'JPEG', exif=exif)
        assert collection_art._open(buf.getvalue()).size == (200, 400)

    def test_nothing_is_built_without_pillow(self):
        with patch.object(collection_art, '_PIL_ERROR', 'No module named PIL'):
            assert collection_art.available() is False
            assert collection_art.fit_poster(png(10, 10)) is None
            assert collection_art.text_card('X') is None


# =============================================================================
# StudioInfo / StashStudioLookup
# =============================================================================

class TestStudioInfo:

    def test_from_graphql_reads_parent(self):
        info = StudioInfo.from_graphql({
            'name': 'Blacked', 'details': ' A site. ', 'image_path': LOGO_URL,
            'parent_studio': {'name': 'Vixen', 'details': None, 'image_path': NO_LOGO_URL},
        })
        assert info.name == 'Blacked' and info.details == 'A site.'
        assert info.has_logo is True
        assert info.parent.name == 'Vixen' and info.parent.has_logo is False

    @pytest.mark.parametrize('raw', [None, {}, {'name': ''}, 'Blacked'])
    def test_from_graphql_without_a_studio(self, raw):
        assert StudioInfo.from_graphql(raw) is None

    def test_no_image_url_means_no_logo(self):
        assert StudioInfo(name='X').has_logo is False


def _response(payload):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__.return_value = resp
    return resp


@pytest.mark.stash_graphql
class TestStashStudioLookup:

    def _lookup(self, **config):
        return StashStudioLookup(make_config(**config))

    def test_exact_name_match_and_cache(self):
        studios = [{'name': 'blacked', 'image_path': ''}, {'name': 'Blacked', 'details': 'x', 'image_path': LOGO_URL}]
        with patch('urllib.request.urlopen',
                   return_value=_response({'data': {'findStudios': {'studios': studios}}})) as urlopen:
            lookup = self._lookup()
            first = lookup.lookup('Blacked')
            second = lookup.lookup('BLACKED')
        assert first.details == 'x' and second is first
        assert urlopen.call_count == 1
        req = urlopen.call_args[0][0]
        assert req.full_url == 'http://stash:9999/graphql'
        assert req.get_header('Apikey') == 'key'
        assert json.loads(req.data)['variables'] == {'name': 'Blacked'}

    def test_case_insensitive_match(self):
        studios = [{'name': 'BLACKED', 'image_path': ''}]
        with patch('urllib.request.urlopen',
                   return_value=_response({'data': {'findStudios': {'studios': studios}}})):
            assert self._lookup().lookup('Blacked').name == 'BLACKED'

    def test_falls_back_to_the_scenes_own_studio(self):
        responses = [
            _response({'data': {'findStudios': {'studios': []}}}),
            _response({'data': {'findScene': {'studio': {'name': 'Hustler’s', 'image_path': ''}}}}),
        ]
        with patch('urllib.request.urlopen', side_effect=responses) as urlopen:
            info = self._lookup(stash_session_cookie='session=1').lookup("Hustler's", scene_id=42)
        assert info.name == 'Hustler’s'
        assert json.loads(urlopen.call_args[0][0].data)['variables'] == {'id': '42'}
        assert urlopen.call_args[0][0].get_header('Cookie') == 'session=1'

    def test_unknown_studio_is_not_cached(self):
        with patch('urllib.request.urlopen',
                   return_value=_response({'data': {'findStudios': {'studios': []}}})) as urlopen:
            lookup = self._lookup()
            assert lookup.lookup('Nobody') is None
            assert lookup.lookup('Nobody') is None
        assert urlopen.call_count == 2

    def test_cleaned_up_name_matches_stash_name(self):
        studios = [{'name': 'Hustler’s', 'image_path': ''}]
        with patch('urllib.request.urlopen',
                   return_value=_response({'data': {'findStudios': {'studios': studios}}})):
            assert self._lookup().lookup("Hustler's").name == 'Hustler’s'

    def test_scene_that_moved_to_another_studio_is_not_used(self):
        responses = [
            _response({'data': {'findStudios': {'studios': []}}}),
            _response({'data': {'findScene': {'studio': {'name': 'Bar', 'image_path': ''}}}}),
            _response({'data': {'findStudios': {'studios': []}}}),
            _response({'data': {'findScene': {'studio': None}}}),
        ]
        with patch('urllib.request.urlopen', side_effect=responses):
            lookup = self._lookup()
            assert lookup.lookup('Foo', scene_id=1) is None
            assert lookup.lookup('Foo', scene_id=2) is None

    def test_unreachable_stash_fails_fast_for_a_while(self):
        import urllib.error
        from worker.studio_collections import StashUnavailable
        with patch('urllib.request.urlopen', side_effect=urllib.error.URLError('refused')) as urlopen:
            lookup = self._lookup()
            for name in ('A', 'B', 'C'):
                with pytest.raises(StashUnavailable):
                    lookup.lookup(name)
        assert urlopen.call_count == 1
        lookup._down_until = 0
        with patch('urllib.request.urlopen',
                   return_value=_response({'data': {'findStudios': {'studios': [{'name': 'A'}]}}})):
            assert lookup.lookup('A').name == 'A'

    def test_graphql_errors_raise_and_are_not_cached(self):
        with patch('urllib.request.urlopen',
                   return_value=_response({'errors': [{'message': 'bad'}]})) as urlopen:
            lookup = self._lookup()
            for _ in range(2):
                with pytest.raises(RuntimeError, match='GraphQL'):
                    lookup.lookup('Blacked')
        assert urlopen.call_count == 2

    @pytest.mark.parametrize('url', [None, '', MagicMock()])
    def test_needs_a_stash_url(self, url):
        with pytest.raises(RuntimeError, match='stash_url'):
            self._lookup(stash_url=url).lookup('Blacked')


def test_lookups_are_offline_by_default():
    with pytest.raises(RuntimeError, match='offline'):
        StashStudioLookup(make_config()).lookup('Blacked')


# =============================================================================
# StudioCollections.plan
# =============================================================================

class TestPlan:

    def test_plain_studio_name_by_default(self, tmp_path):
        plan = manager(tmp_path, {'Blacked': BLACKED}).plan('Blacked', scene_id=5)
        assert plan.names == ('Blacked',) and plan.complete
        assert plan.studios['Blacked'] == (BLACKED, '')

    def test_site_and_network_with_prefixes(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_network=True,
                    collection_site_prefix='Site: ', collection_network_prefix='Network: ')
        plan = m.plan('Blacked', scene_id=5)
        assert plan.names == ('Site: Blacked', 'Network: Vixen Media Group')
        assert plan.studios['Network: Vixen Media Group'] == (VIXEN, 'Network: ')
        assert m.lookup.calls == [('Blacked', 5)]

    def test_studio_without_parent_has_no_network(self, tmp_path):
        m = manager(tmp_path, {'Vixen Media Group': VIXEN}, collection_network=True)
        assert m.plan('Vixen Media Group').names == ('Vixen Media Group',)

    def test_network_named_like_the_site_is_not_added_twice(self, tmp_path):
        child = StudioInfo(name='Vixen', parent=StudioInfo(name='vixen'))
        m = manager(tmp_path, {'Vixen': child}, collection_network=True)
        assert m.plan('Vixen').names == ('Vixen',)

    def test_lookup_failure_with_networks_on_is_incomplete(self, tmp_path):
        m = manager(tmp_path, error=RuntimeError('down'), collection_network=True)
        plan = m.plan('Blacked')
        assert plan.names == ('Blacked',) and plan.complete is False

    def test_unknown_studio_with_networks_off_is_complete(self, tmp_path):
        plan = manager(tmp_path, {}).plan('Blacked')
        assert plan.complete is True
        assert plan.studios['Blacked'][0] == StudioInfo(name='Blacked')

    def test_no_lookup_when_nothing_needs_it(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False)
        m.plan('Blacked')
        assert m.lookup.calls == []

    def test_network_name_is_cleaned_up(self, tmp_path):
        vmg = StudioInfo(name='Vixen\u200b Media  Group', image_url='')
        studio = StudioInfo(name='Blacked', image_url='', parent=vmg)
        plan = manager(tmp_path, {'Blacked': studio}, collection_network=True,
                       collection_network_prefix='Network: ').plan('Blacked')
        assert plan.names == ('Blacked', 'Network: Vixen Media Group')

    def test_only_keeps_the_named_collections(self, tmp_path):
        plan = manager(tmp_path, {'Blacked': BLACKED}, collection_network=True).plan('Blacked')
        narrowed = plan.only(['BLACKED', 'Something else'])
        assert narrowed.names == ('Blacked',) and set(narrowed.studios) == {'Blacked'}

    def test_non_string_settings_fall_back_to_defaults(self, tmp_path):
        m = StudioCollections(MagicMock(), None, MagicMock(), lookup=FakeLookup())
        assert (m.site_prefix, m.network_prefix, m.network_enabled, m.details_enabled,
                m.text_posters, m.sort_ignore_prefix) == ('', '', False, True, False, False)


# =============================================================================
# StudioCollections.dress
# =============================================================================

def _registry(tmp_path):
    return json.loads((tmp_path / REGISTRY_FILE).read_text())['collections']


def _after_upload(coll, poster_key):
    """Make reload() after uploadPoster show the uploaded poster."""
    def reload():
        coll.thumb = '/library/metadata/1/thumb/100'
        coll.posters.return_value = _posters(poster_key)
    coll.reload.side_effect = reload


class TestDress:

    def test_logo_poster_and_summary_on_plex_default(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        _after_upload(coll, 'upload://posters/abc')
        item = make_item({'Blacked': coll})

        m.dress(item, m.plan('Blacked'))

        coll.editSummary.assert_called_once_with('A site.')
        coll.uploadPoster.assert_called_once()
        assert 'filepath' in coll.uploadPoster.call_args.kwargs
        entry = _registry(tmp_path)['5|blacked']
        assert entry['summary'] == 'A site.'
        assert entry['poster'] == 'upload://posters/abc'

    def test_uploaded_file_is_a_portrait_jpeg(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        seen = {}
        coll.uploadPoster.side_effect = lambda filepath: seen.update(data=open(filepath, 'rb').read())
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        assert jpeg_size(seen['data']) == ('JPEG', (1000, 1500))

    def test_user_poster_and_summary_are_left_alone(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked', thumb='/library/metadata/1/thumb/5', summary='Mine.',
                               poster='upload://posters/users-own')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.editSummary.assert_not_called()
        coll.uploadPoster.assert_not_called()
        assert not (tmp_path / REGISTRY_FILE).exists()

    def test_our_poster_and_summary_follow_stash_changes(self, tmp_path):
        old = StudioInfo(name='Blacked', details='Old.', image_url=LOGO_URL)
        m = manager(tmp_path, {'Blacked': old}, images={LOGO_URL: png(600, 200), NEW_LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        _after_upload(coll, 'upload://posters/1')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))

        # Next run: Stash has a new logo and description; Plex still shows
        # ours, though adding items has changed the collection's thumb URL.
        new = StudioInfo(name='Blacked', details='New.', image_url=NEW_LOGO_URL)
        m2 = manager(tmp_path, {'Blacked': new}, images={NEW_LOGO_URL: png(600, 200)})
        coll2 = make_collection('Blacked', thumb='/library/metadata/1/thumb/999', summary='Old.',
                                poster='upload://posters/1')
        _after_upload(coll2, 'upload://posters/2')
        m2.dress(make_item({'Blacked': coll2}), m2.plan('Blacked'))

        coll2.editSummary.assert_called_once_with('New.')
        coll2.uploadPoster.assert_called_once()
        assert _registry(tmp_path)['5|blacked']['poster'] == 'upload://posters/2'

    def test_unchanged_logo_is_not_uploaded_again(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        _after_upload(coll, 'upload://posters/1')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))

        m2 = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll2 = make_collection('Blacked', thumb='/library/metadata/1/thumb/7', summary='A site.',
                                poster='upload://posters/1')
        m2.dress(make_item({'Blacked': coll2}), m2.plan('Blacked'))
        coll2.uploadPoster.assert_not_called()
        coll2.editSummary.assert_not_called()

    def test_each_collection_is_dressed_once_per_run(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        item = make_item({'Blacked': coll})
        m.dress(item, m.plan('Blacked'))
        m.dress(item, m.plan('Blacked'))
        assert item.section.return_value.collection.call_count == 1
        assert coll.uploadPoster.call_count == 1

    def test_svg_logo_without_text_posters_gets_no_poster(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: SVG})
        coll = make_collection('Blacked')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()

    def test_svg_logo_with_text_posters_gets_a_name_card(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: SVG},
                    collection_text_posters=True, collection_site_prefix='Site: ')
        coll = make_collection('Site: Blacked')
        with patch.object(collection_art, 'text_card', wraps=collection_art.text_card) as card:
            m.dress(make_item({'Site: Blacked': coll}), m.plan('Blacked'))
        card.assert_called_once_with('Blacked')
        coll.uploadPoster.assert_called_once()

    def test_studio_without_logo(self, tmp_path):
        plain = StudioInfo(name='Blacked', image_url=NO_LOGO_URL)
        m = manager(tmp_path, {'Blacked': plain})
        coll = make_collection('Blacked')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()
        m.fetch_image.assert_not_called()

        m2 = manager(tmp_path / 'b', {'Blacked': plain}, collection_text_posters=True)
        (tmp_path / 'b').mkdir()
        coll2 = make_collection('Blacked', thumb=None)
        m2.dress(make_item({'Blacked': coll2}), m2.plan('Blacked'))
        coll2.uploadPoster.assert_called_once()

    def test_logo_fetch_failure_gets_no_poster(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={})
        coll = make_collection('Blacked')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()

    def test_no_poster_without_pillow(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        with patch.object(collection_art, '_PIL_ERROR', 'missing'):
            m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()
        coll.editSummary.assert_called_once_with('A site.')

    def test_reload_failure_after_upload_is_not_fatal(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        coll.reload.side_effect = RuntimeError('timeout')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        # Unknown poster key: next run treats the poster as the user's and keeps it.
        assert _registry(tmp_path)['5|blacked']['poster'] == ''

    def test_user_picking_plex_default_again_gets_the_logo(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked', thumb='/library/metadata/1/thumb/5', poster='default://')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_called_once()

    def test_no_selected_poster_counts_as_not_ours(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked', thumb='/library/metadata/1/thumb/5', poster=None)
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()

    def test_log_names_what_the_poster_was_made_from(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: SVG}, collection_text_posters=True)
        with patch('worker.studio_collections.log_info') as info:
            m.dress(make_item({'Blacked': make_collection('Blacked')}), m.plan('Blacked'))
        assert info.call_args.args[0] == "Collection 'Blacked': poster set from its name"

    def test_network_collection_gets_the_parents_details(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)},
                    collection_network=True, collection_network_prefix='Network: ')
        site, network = make_collection('Blacked'), make_collection('Network: Vixen Media Group')
        m.dress(make_item({'Blacked': site, 'Network: Vixen Media Group': network}), m.plan('Blacked'))
        site.editSummary.assert_called_once_with('A site.')
        network.editSummary.assert_called_once_with('The network.')

    def test_sort_title_without_prefix(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False,
                    collection_site_prefix='Site: ', collection_sort_ignore_prefix=True)
        coll = make_collection('Site: Blacked')
        m.dress(make_item({'Site: Blacked': coll}), m.plan('Blacked'))
        coll.editSortTitle.assert_called_once_with('Blacked')
        coll.editSummary.assert_not_called()

    def test_sort_title_already_set(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False,
                    collection_site_prefix='Site: ', collection_sort_ignore_prefix=True)
        coll = make_collection('Site: Blacked', title_sort='Blacked')
        m.dress(make_item({'Site: Blacked': coll}), m.plan('Blacked'))
        coll.editSortTitle.assert_not_called()

    def test_nothing_to_do_with_details_and_sorting_off(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False)
        item = make_item({})
        m.dress(item, m.plan('Blacked'))
        item.section.assert_not_called()

    def test_missing_collection_and_unreachable_section(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED})
        with patch('worker.studio_collections.log_debug') as debug:
            m.dress(make_item({}), m.plan('Blacked'))
        assert "Collection 'Blacked' not found" in debug.call_args.args[0]

        item = MagicMock()
        item.section.side_effect = RuntimeError('down')
        with patch('worker.studio_collections.log_warn') as warn:
            manager(tmp_path, {'Blacked': BLACKED}).dress(item, m.plan('Blacked'))
        assert 'Could not reach the Plex library' in warn.call_args.args[0]
        assert not (tmp_path / REGISTRY_FILE).exists()

    def test_each_library_has_its_own_collection(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        first, second = make_collection('Blacked'), make_collection('Blacked')
        _after_upload(first, 'upload://posters/1')
        _after_upload(second, 'upload://posters/2')
        item_a, item_b = make_item({'Blacked': first}), make_item({'Blacked': second})
        item_b.section.return_value.key = 6

        m.dress(item_a, m.plan('Blacked'))
        m.dress(item_b, m.plan('Blacked'))

        first.uploadPoster.assert_called_once()
        second.uploadPoster.assert_called_once()
        registry = _registry(tmp_path)
        assert registry['5|blacked']['poster'] == 'upload://posters/1'
        assert registry['6|blacked']['poster'] == 'upload://posters/2'

    def test_collection_not_in_plex_yet_is_tried_with_a_later_scene(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED})
        coll = make_collection('Blacked')
        m.dress(make_item({}), m.plan('Blacked'))
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.editSummary.assert_called_once_with('A site.')

    def test_failed_lookup_dresses_nothing(self, tmp_path):
        m = manager(tmp_path, error=RuntimeError('Stash down'))
        item = make_item({'Blacked': make_collection('Blacked')})
        with patch('worker.studio_collections.log_warn'):
            plan = m.plan('Blacked')
        assert plan.looked_up is False
        m.dress(item, plan)
        item.section.assert_not_called()

    def test_summary_is_recorded_even_if_the_poster_fails(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        coll.uploadPoster.side_effect = RuntimeError('500')
        with patch('worker.studio_collections.log_warn'):
            m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        assert _registry(tmp_path)['5|blacked']['summary'] == 'A site.'

    def test_summary_already_matching_stash_is_adopted(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED})
        coll = make_collection('Blacked', summary='A site.')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.editSummary.assert_not_called()
        assert _registry(tmp_path)['5|blacked']['summary'] == 'A site.'

    def test_logo_fetch_failure_does_not_settle_for_a_name_card(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, images={}, collection_text_posters=True)
        coll = make_collection('Blacked')
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.uploadPoster.assert_not_called()
        assert 'poster' not in _registry(tmp_path)['5|blacked']

    def test_temporary_poster_file_is_removed(self, tmp_path):
        import os
        m = manager(tmp_path, {'Blacked': BLACKED}, images={LOGO_URL: png(600, 200)})
        coll = make_collection('Blacked')
        uploaded = []
        coll.uploadPoster.side_effect = lambda filepath: uploaded.append(filepath)
        m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        assert len(uploaded) == 1 and not os.path.exists(uploaded[0])

    def test_poster_fingerprint_ignores_the_stash_address(self, tmp_path):
        m = manager(tmp_path)
        here = StudioInfo(name='B', image_url='http://stash:9999/studio/7/image?t=1')
        there = StudioInfo(name='B', image_url='https://stash.example/studio/7/image?t=1')
        assert m._poster_source(here) == m._poster_source(there)

    def test_sort_title_is_recorded_and_follows_prefix_changes(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False,
                    collection_site_prefix='Site: ', collection_sort_ignore_prefix=True)
        coll = make_collection('Site: Blacked')
        m.dress(make_item({'Site: Blacked': coll}), m.plan('Blacked'))
        assert _registry(tmp_path)['5|site: blacked']['sort'] == 'Blacked'

        # Still showing our sort title: a new run may change it again.
        coll.titleSort = 'Blacked'
        m2 = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False,
                     collection_site_prefix='Site: ', collection_sort_ignore_prefix=True)
        with patch('worker.studio_collections._strip_prefix', return_value='Blacked!'):
            m2.dress(make_item({'Site: Blacked': coll}), m2.plan('Blacked'))
        coll.editSortTitle.assert_called_with('Blacked!')

    def test_users_own_sort_title_is_kept(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED}, collection_details=False,
                    collection_site_prefix='Site: ', collection_sort_ignore_prefix=True)
        coll = make_collection('Site: Blacked', title_sort='aaa Blacked')
        m.dress(make_item({'Site: Blacked': coll}), m.plan('Blacked'))
        coll.editSortTitle.assert_not_called()

    def test_registry_is_written_at_most_every_few_seconds(self, tmp_path, monkeypatch):
        monkeypatch.setattr(studio_collections, '_SAVE_INTERVAL_SECONDS', 3600)
        m = manager(tmp_path, {'Blacked': BLACKED})
        m._last_save = __import__('time').monotonic()
        m.dress(make_item({'Blacked': make_collection('Blacked')}), m.plan('Blacked'))
        assert not (tmp_path / REGISTRY_FILE).exists()
        m.flush()
        assert '5|blacked' in _registry(tmp_path)
        assert not (tmp_path / f'{REGISTRY_FILE}.tmp').exists()

    def test_errors_while_dressing_are_contained_and_retried(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED})
        coll = make_collection('Blacked')
        coll.editSummary.side_effect = RuntimeError('500')
        item = make_item({'Blacked': coll})
        with patch('worker.studio_collections.log_warn') as warn:
            for _ in range(5):
                m.dress(item, m.plan('Blacked'))
        assert coll.editSummary.call_count == studio_collections._MAX_ATTEMPTS
        assert "Could not dress collection 'Blacked'" in warn.call_args.args[0]

    def test_corrupt_registry_is_set_aside(self, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text('{not json')
        m = manager(tmp_path, {'Blacked': BLACKED})
        m.dress(make_item({'Blacked': make_collection('Blacked')}), m.plan('Blacked'))
        assert (tmp_path / f'{REGISTRY_FILE}.bad').read_text() == '{not json'
        assert '5|blacked' in _registry(tmp_path)

    def test_no_data_dir_keeps_records_in_memory(self, tmp_path):
        m = StudioCollections(make_config(), None, MagicMock(), lookup=FakeLookup({'Blacked': BLACKED}))
        m.dress(make_item({'Blacked': make_collection('Blacked')}), m.plan('Blacked'))
        m.flush()
        assert m._load_registry()['5|blacked']['summary'] == 'A site.'

    def test_registry_save_failure_is_not_fatal(self, tmp_path):
        m = StudioCollections(make_config(), str(tmp_path / 'missing'), MagicMock(),
                              lookup=FakeLookup({'Blacked': BLACKED}))
        coll = make_collection('Blacked')
        with patch('worker.studio_collections.log_warn') as warn:
            m.dress(make_item({'Blacked': coll}), m.plan('Blacked'))
        coll.editSummary.assert_called_once()
        assert f'Could not save {REGISTRY_FILE}' in warn.call_args.args[0]


# =============================================================================
# StudioCollections.remove_if_empty
# =============================================================================

class TestManaged:

    def test_recorded_collection_is_ours(self, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps({'collections': {'5|old name': {'sort': 'x'}}}))
        m = manager(tmp_path)
        assert m.managed(make_item({}), ['Old Name']) == ['Old Name']

    def test_record_in_another_library_does_not_count(self, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps({'collections': {'6|old name': {'sort': 'x'}}}))
        m = manager(tmp_path)
        assert m.managed(make_item({}), ['Old Name']) == []

    def test_prefixed_names_are_ours_any_case(self, tmp_path):
        m = manager(tmp_path, collection_site_prefix='Site: ', collection_network_prefix='Network: ')
        names = ['site: Anyone', 'Network: Someone', 'Studio: Example Studio', 'Favourites']
        assert m.managed(make_item({}), names) == ['site: Anyone', 'Network: Someone']

    def test_studio_names_are_ours(self, tmp_path):
        m = manager(tmp_path, studios={'Blacked': BLACKED})
        assert m.managed(make_item({}), ['Blacked', 'Favourites']) == ['Blacked']

    def test_answers_are_kept_for_the_run(self, tmp_path):
        m = manager(tmp_path, studios={'Blacked': BLACKED})
        for _ in range(3):
            m.managed(make_item({}), ['Blacked', 'Favourites'])
        assert [c[0] for c in m.lookup.calls] == ['Blacked', 'Favourites']

    def test_failed_lookup_keeps_the_name_and_asks_again(self, tmp_path):
        m = manager(tmp_path, error=RuntimeError('down'))
        assert m.managed(make_item({}), ['Blacked']) == []
        assert m.managed(make_item({}), ['Blacked']) == []
        assert len(m.lookup.calls) == 2

    def test_unreachable_library_still_uses_prefixes(self, tmp_path):
        m = manager(tmp_path, collection_site_prefix='Site: ')
        item = make_item({})
        item.section.side_effect = RuntimeError('no section')
        assert m.managed(item, ['Site: Blacked', 'Favourites']) == ['Site: Blacked']

    def test_blank_prefix_counts_for_nothing(self, tmp_path):
        m = manager(tmp_path, collection_site_prefix=' ')
        assert m.managed(make_item({}), ['Favourites']) == []

    def test_nothing_to_check(self, tmp_path):
        m = manager(tmp_path)
        assert m.managed(make_item({}), []) == [] and m.lookup.calls == []


class TestRemoveIfEmpty:

    def _managed(self, tmp_path, *names):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps(
            {'collections': {f'5|{n.casefold()}': {'summary': 'x'} for n in names}}))
        return manager(tmp_path)

    def test_deletes_empty_managed_collection(self, tmp_path):
        m = self._managed(tmp_path, 'Old Site')
        coll = make_collection('Old Site', child_count=0)
        m.remove_if_empty(make_item({'Old Site': coll}), ['Old Site'])
        coll.delete.assert_called_once()
        assert _registry(tmp_path) == {}

    def test_keeps_collections_that_still_hold_items(self, tmp_path):
        m = self._managed(tmp_path, 'Old Site')
        coll = make_collection('Old Site', child_count=2)
        m.remove_if_empty(make_item({'Old Site': coll}), ['Old Site'])
        coll.delete.assert_not_called()

    def test_never_deletes_unmanaged_collections(self, tmp_path):
        m = self._managed(tmp_path)
        item = make_item({'Favourites': make_collection('Favourites', child_count=0)})
        m.remove_if_empty(item, ['Favourites'])
        item.section.return_value.collection.assert_not_called()

    def test_keeps_empty_collection_the_user_changed(self, tmp_path):
        for changed in (dict(summary='My words'), dict(title_sort='zzz'),
                        dict(thumb='/library/metadata/1/thumb/9', poster='upload://posters/mine')):
            m = self._managed(tmp_path, 'Old Site')
            coll = make_collection('Old Site', child_count=0, **changed)
            m.remove_if_empty(make_item({'Old Site': coll}), ['Old Site'])
            coll.delete.assert_not_called()

    def test_deletes_empty_collection_still_showing_our_work(self, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps({'collections': {'5|old site': {
            'summary': 'x', 'sort': 'Site', 'poster': 'upload://posters/ours'}}}))
        coll = make_collection('Old Site', child_count=0, summary='x', title_sort='Site',
                               thumb='/library/metadata/1/thumb/9', poster='upload://posters/ours')
        manager(tmp_path).remove_if_empty(make_item({'Old Site': coll}), ['Old Site'])
        coll.delete.assert_called_once()

    def test_reload_shows_new_items(self, tmp_path):
        m = self._managed(tmp_path, 'Old Site')
        coll = make_collection('Old Site', child_count=0)
        coll.reload.side_effect = lambda: setattr(coll, 'childCount', 4)
        m.remove_if_empty(make_item({'Old Site': coll}), ['Old Site'])
        coll.delete.assert_not_called()

    def test_record_in_another_library_is_not_used(self, tmp_path):
        m = self._managed(tmp_path, 'Old Site')
        coll = make_collection('Old Site', child_count=0)
        item = make_item({'Old Site': coll})
        item.section.return_value.key = 6
        m.remove_if_empty(item, ['Old Site'])
        coll.delete.assert_not_called()

    def test_recreated_collection_is_dressed_again(self, tmp_path):
        m = manager(tmp_path, {'Blacked': BLACKED})
        first = make_collection('Blacked')
        m.dress(make_item({'Blacked': first}), m.plan('Blacked'))
        first.childCount = 0
        first.summary = 'A site.'
        m.remove_if_empty(make_item({'Blacked': first}), ['Blacked'])
        first.delete.assert_called_once()

        again = make_collection('Blacked')
        m.dress(make_item({'Blacked': again}), m.plan('Blacked'))
        again.editSummary.assert_called_once_with('A site.')

    def test_errors_are_contained(self, tmp_path):
        m = self._managed(tmp_path, 'Old Site')
        with patch('worker.studio_collections.log_debug') as debug:
            m.remove_if_empty(make_item({}), ['Old Site'])
            assert "Could not tidy collection 'Old Site'" in debug.call_args.args[0]
            item = MagicMock()
            item.section.side_effect = RuntimeError('down')
            m.remove_if_empty(item, ['Old Site'])
            assert 'Could not reach the Plex library' in debug.call_args.args[0]
        assert '5|old site' in _registry(tmp_path)


# =============================================================================
# SyncWorker integration
# =============================================================================

@pytest.fixture
def worker(mock_queue_manager, mock_dlq, mock_config, tmp_path):
    from worker.processor import SyncWorker

    mock_config.preserve_plex_edits = False
    mock_config.collection_site_prefix = 'Site: '
    mock_config.collection_network = True
    mock_config.collection_network_prefix = 'Network: '
    mock_config.collection_details = True
    mock_config.collection_text_posters = False
    mock_config.collection_sort_ignore_prefix = False
    w = SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq,
                   config=mock_config, data_dir=str(tmp_path))
    w._studio_collections = StudioCollections(
        mock_config, str(tmp_path), MagicMock(return_value=None),
        lookup=FakeLookup({'Blacked': BLACKED}))
    yield w
    w.close()


def _tag(name):
    t = MagicMock()
    t.tag = name
    return t


def _item(*collections):
    item = make_item({})
    item.collections = [_tag(c) for c in collections]
    return item


class TestWorkerCollections:

    def _sync(self, worker, item, studio='Blacked', scene_id=9):
        from validation.errors import PartialSyncResult
        result = PartialSyncResult()
        return worker._sync_collection(item, {'studio': studio}, result, scene_id=scene_id), result

    def test_adds_site_and_network(self, worker):
        item = _item()
        needs_reload, result = self._sync(worker, item)
        assert needs_reload is True and 'collection' in result.fields_updated
        item.edit.assert_called_once_with(**{
            'collection[0].tag.tag': 'Site: Blacked',
            'collection[1].tag.tag': 'Network: Vixen Media Group',
            'collection.locked': 1,
        })
        assert worker._studio_collections.lookup.calls == [('Blacked', 9)]

    def test_already_in_both_any_case(self, worker):
        item = _item('site: blacked', 'NETWORK: VIXEN MEDIA GROUP')
        needs_reload, _ = self._sync(worker, item)
        assert needs_reload is False
        item.edit.assert_not_called()

    def test_moves_from_old_name_and_tidies_it(self, worker, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps({'collections': {'5|blacked': {'summary': 'x'}}}))
        old = make_collection('Blacked', child_count=0)
        item = _item('Blacked', 'Site: Blacked', 'Network: Vixen Media Group')
        item.section.return_value.collection.side_effect = (
            lambda name: old if name == 'Blacked' else make_collection(name))
        self._sync(worker, item)
        item.edit.assert_called_once_with(**{
            'collection[0].tag.tag': 'Site: Blacked',
            'collection[1].tag.tag': 'Network: Vixen Media Group',
            'collection[].tag.tag-': 'Blacked',
            'collection.locked': 1,
        })
        old.delete.assert_called_once()

    def test_unknown_network_keeps_other_collections(self, worker):
        worker._studio_collections.lookup = FakeLookup(error=RuntimeError('Stash down'))
        item = _item('Network: Vixen Media Group')
        self._sync(worker, item)
        item.edit.assert_called_once_with(**{
            'collection[0].tag.tag': 'Site: Blacked',
            'collection[1].tag.tag': 'Network: Vixen Media Group',
            'collection.locked': 1,
        })

    def test_users_own_collections_stay(self, worker):
        item = _item('My favourites', 'Studio: Example Studio', 'Network: Old Network')
        self._sync(worker, item)
        item.edit.assert_called_once_with(**{
            'collection[0].tag.tag': 'Site: Blacked',
            'collection[1].tag.tag': 'Network: Vixen Media Group',
            'collection[2].tag.tag': 'My favourites',
            'collection[3].tag.tag': 'Studio: Example Studio',
            'collection[].tag.tag-': 'Network: Old Network',
            'collection.locked': 1,
        })

    def test_old_plain_studio_name_is_taken_off(self, worker):
        item = _item('Blacked', 'Site: Blacked', 'Network: Vixen Media Group')
        self._sync(worker, item)
        assert item.edit.call_args.kwargs['collection[].tag.tag-'] == 'Blacked'

    def test_name_kept_when_stash_cannot_say_if_it_is_a_studio(self, worker):
        class DownForOthers(FakeLookup):
            def lookup(self, name, scene_id=None):
                if name != 'Blacked':
                    raise RuntimeError('Stash down')
                return super().lookup(name, scene_id)
        worker._studio_collections.lookup = DownForOthers({'Blacked': BLACKED})
        item = _item('Brazzers')
        self._sync(worker, item)
        edits = item.edit.call_args.kwargs
        assert 'collection[].tag.tag-' not in edits
        assert 'Brazzers' in edits.values()

    def test_cleared_studio_keeps_users_collections(self, worker):
        item = _item('Site: Blacked', 'My favourites')
        needs_reload, _ = self._sync(worker, item, studio=None)
        assert needs_reload is True
        item.edit.assert_called_once_with(**{
            'collection.locked': 1,
            'collection[].tag.tag-': 'Site: Blacked',
        })

    def test_cleared_studio_with_only_users_collections_removes_nothing(self, worker):
        item = _item('My favourites')
        self._sync(worker, item, studio=None)
        item.edit.assert_called_once_with(**{'collection.locked': 1})

    def test_cleared_studio_tidies_old_collections(self, worker, tmp_path):
        (tmp_path / REGISTRY_FILE).write_text(json.dumps({'collections': {'5|site: blacked': {'summary': 'x'}}}))
        old = make_collection('Site: Blacked', child_count=0)
        item = _item('Site: Blacked')
        item.section.return_value.collection.side_effect = lambda name: old
        needs_reload, _ = self._sync(worker, item, studio=None)
        assert needs_reload is True
        old.delete.assert_called_once()

    def test_preserved_membership_still_gets_dressed(self, worker):
        worker.config.preserve_plex_edits = True
        coll = make_collection('Site: Blacked')
        item = _item('Site: Blacked', 'My favourites')
        item.section.return_value.collection.side_effect = (
            lambda name: coll if name == 'Site: Blacked' else make_collection(name))
        needs_reload, result = self._sync(worker, item)
        assert needs_reload is False and result.fields_updated == []
        item.edit.assert_not_called()
        coll.editSummary.assert_called_once_with('A site.')
        looked_up = [c.args[0] for c in item.section.return_value.collection.call_args_list]
        assert looked_up == ['Site: Blacked']

    def test_close_writes_the_registry(self, worker, tmp_path, monkeypatch):
        monkeypatch.setattr(studio_collections, '_SAVE_INTERVAL_SECONDS', 3600)
        helper = worker._studio_collections
        helper._last_save = __import__('time').monotonic()
        helper.dress(make_item({'Site: Blacked': make_collection('Site: Blacked')}), helper.plan('Blacked'))
        assert not (tmp_path / REGISTRY_FILE).exists()
        worker.close()
        assert '5|site: blacked' in _registry(tmp_path)

    def test_dressing_failure_does_not_fail_the_sync(self, worker):
        worker._studio_collections.dress = MagicMock(side_effect=RuntimeError('boom'))
        with patch('worker.processor.log_warn') as warn:
            needs_reload, result = self._sync(worker, _item())
        assert needs_reload is True and 'collection' in result.fields_updated
        assert result.warnings == []
        assert 'Failed to set collection details: boom' in warn.call_args.args[0]

    def test_plan_failure_is_a_warning(self, worker):
        worker._studio_collections.plan = MagicMock(side_effect=RuntimeError('boom'))
        needs_reload, result = self._sync(worker, _item())
        assert needs_reload is False and [w.field_name for w in result.warnings] == ['collection']

    def test_tidy_failure_is_not_fatal(self, worker):
        worker._studio_collections.remove_if_empty = MagicMock(side_effect=RuntimeError('boom'))
        needs_reload, result = self._sync(worker, _item('Site: Other'))
        assert needs_reload is True and result.warnings == []
        worker._studio_collections.remove_if_empty.assert_called_once()

    def test_helper_is_created_lazily(self, mock_queue_manager, mock_dlq, mock_config, tmp_path):
        from worker.processor import SyncWorker
        w = SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq,
                       config=mock_config, data_dir=str(tmp_path))
        helper = w._get_studio_collections()
        assert isinstance(helper, StudioCollections) and w._get_studio_collections() is helper
        w.close()

    def test_update_metadata_passes_the_scene_id(self, worker):
        worker.config.sync_master = True
        worker.config.sync_collection = True
        item = _item()
        with patch.object(worker, '_build_core_edits', return_value={}), \
                patch.object(worker, '_sync_collection', return_value=False) as sync:
            worker._update_metadata(item, {'studio': 'Blacked'}, scene_id=77)
        assert sync.call_args.kwargs == {'scene_id': 77}


# =============================================================================
# Scene poster style
# =============================================================================

class TestPosterStyle:

    def _upload(self, worker, style, image, visibility=25):
        from validation.errors import PartialSyncResult
        worker.config.poster_style = style
        worker.config.poster_backdrop_visibility = visibility
        seen = {}
        upload = MagicMock(side_effect=lambda filepath: seen.update(data=open(filepath, 'rb').read()))
        with patch.object(worker, '_fetch_stash_image', return_value=image):
            worker._upload_image(MagicMock(), 'http://stash/shot.jpg', upload, 'poster',
                                 PartialSyncResult(), False, transform=worker._poster_transform())
        return seen['data']

    def test_fit_makes_a_portrait_poster(self, worker):
        assert jpeg_size(self._upload(worker, 'fit', png(1920, 1080))) == ('JPEG', (1000, 1500))

    @pytest.mark.parametrize('visibility, low, high', [(0, 0, 8), (100, 245, 255)])
    def test_fit_uses_the_backdrop_visibility_setting(self, worker, visibility, low, high):
        poster = self._upload(worker, 'fit', png(1920, 1080, (255, 255, 255, 255)), visibility)
        assert low <= Image.open(io.BytesIO(poster)).getpixel((500, 5))[0] <= high

    def test_crop_uploads_the_screenshot_unchanged(self, worker):
        shot = png(1920, 1080)
        assert self._upload(worker, 'crop', shot) == shot

    def test_unreadable_screenshot_is_uploaded_unchanged(self, worker):
        truncated = b'\x89PNG\r\n\x1a\n' + b'truncated'  # image magic, but undecodable
        assert self._upload(worker, 'fit', truncated) == truncated

    def test_fit_without_pillow_warns_once_and_uploads_unchanged(self, worker):
        worker.config.poster_style = 'fit'
        with patch.object(collection_art, '_PIL_ERROR', 'missing'), \
                patch('worker.processor.log_warn') as warn:
            assert worker._poster_transform() is None
            assert worker._poster_transform() is None
        assert warn.call_count == 1

    def test_update_metadata_uses_the_transform(self, worker):
        worker.config.sync_master = True
        worker.config.sync_poster = True
        worker.config.sync_background = False
        worker.config.poster_style = 'fit'
        worker.config.poster_backdrop_visibility = 25
        item = _item()
        item.thumb = None
        with patch.object(worker, '_build_core_edits', return_value={}), \
                patch.object(worker, '_upload_image') as upload:
            worker._update_metadata(item, {'poster_url': 'http://stash/shot.jpg'})
        transform = upload.call_args.kwargs['transform']
        assert jpeg_size(transform(png(1920, 1080))) == ('JPEG', (1000, 1500))


# =============================================================================
# Settings
# =============================================================================

class TestSettings:

    def _config(self, **values):
        from validation.config import Stash2PlexConfig
        return Stash2PlexConfig(plex_url='http://plex:32400', plex_token='token-123456', **values)

    def test_defaults_keep_existing_collections(self):
        c = self._config()
        assert (c.collection_site_prefix, c.collection_network, c.collection_network_prefix,
                c.collection_details, c.collection_text_posters, c.collection_sort_ignore_prefix,
                c.poster_style, c.poster_backdrop_visibility) == ('', False, '', True, False, False, 'fit', 25)

    @pytest.mark.parametrize('raw, expected', [
        ('Site:', 'Site: '), ('Site: ', 'Site: '), ('  Site:   ', 'Site: '), ('', ''), ('   ', ''), (None, ''),
    ])
    def test_prefix_ends_in_one_space(self, raw, expected):
        assert self._config(collection_site_prefix=raw).collection_site_prefix == expected

    def test_prefix_must_be_text(self):
        with pytest.raises(Exception):
            self._config(collection_network_prefix=5)

    @pytest.mark.parametrize('raw, expected', [('fit', 'fit'), (' CROP ', 'crop'), ('', 'fit'), (None, 'fit')])
    def test_poster_style(self, raw, expected):
        assert self._config(poster_style=raw).poster_style == expected

    def test_bad_poster_style_falls_back_to_fit(self):
        with patch('validation.config.log_warn') as warn:
            assert self._config(poster_style='stretch').poster_style == 'fit'
        assert "'stretch'" in warn.call_args.args[0]

    @pytest.mark.parametrize('raw, expected', [
        (25, 25), (0, 0), (100, 100), ('40', 40), (' 60% ', 60), (33.6, 34), ('', 25), (None, 25),
    ])
    def test_poster_backdrop_visibility(self, raw, expected):
        assert self._config(poster_backdrop_visibility=raw).poster_backdrop_visibility == expected

    @pytest.mark.parametrize('raw, expected', [
        (-5, 0), (250, 100), ('lots', 25), (True, 25), (float('inf'), 100), ('-inf', 0),
        ('1e999', 100), (10 ** 400, 100), (float('nan'), 25),
    ])
    def test_bad_poster_backdrop_visibility_is_warned_and_fixed(self, raw, expected):
        with patch('validation.config.log_warn') as warn:
            assert self._config(poster_backdrop_visibility=raw).poster_backdrop_visibility == expected
        assert warn.called

    @pytest.mark.parametrize('raw, expected', [(33.6, 34), (12.4, 12), (0.4, 0), (99.5, 100), (-0.0, 0)])
    def test_rounding_an_in_range_value_is_not_warned_about(self, raw, expected):
        with patch('validation.config.log_warn') as warn:
            value = self._config(poster_backdrop_visibility=raw).poster_backdrop_visibility
        assert value == expected and isinstance(value, int)
        warn.assert_not_called()

    @pytest.mark.parametrize('field', ['collection_network', 'collection_details',
                                       'collection_text_posters', 'collection_sort_ignore_prefix'])
    def test_boolean_strings(self, field):
        assert getattr(self._config(**{field: 'false'}), field) is False
        assert getattr(self._config(**{field: 'true'}), field) is True

    def test_log_config_mentions_collections(self):
        with patch('validation.config.log_info') as info:
            self._config(collection_site_prefix='Site:').log_config()
        logged = ' '.join(str(c.args[0]) for c in info.call_args_list)
        assert "site_prefix='Site: '" in logged and 'Scene poster style: fit' in logged
