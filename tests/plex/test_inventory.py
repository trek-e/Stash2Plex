"""Tests for plex.inventory: listing Plex libraries' files a page at a time."""

import xml.etree.ElementTree as ET
from unittest.mock import MagicMock

import pytest

from plex.inventory import PlexSection, item_metadata, iter_files, list_sections


SECTIONS_XML = b"""<MediaContainer size="4">
  <Directory key="1" title="Scenes" type="movie">
    <Location path="/media/scenes"/><Location path="/media/more"/>
  </Directory>
  <Directory key="2" title="Series" type="show"><Location path="/media/series"/></Directory>
  <Directory key="3" title="Music" type="artist"><Location path="/media/music"/></Directory>
  <Directory key="4" title="Photos" type="photo"><Location path="/media/photos"/></Directory>
</MediaContainer>"""


def _session(pages):
    """A requests-like session answering from {path: [xml, ...]}, in order."""
    calls = []
    remaining = {k: list(v) for k, v in pages.items()}

    def get(url, params=None, headers=None, timeout=None):
        path = url.split('32400', 1)[1]
        calls.append((path, dict(params or {}), dict(headers or {})))
        resp = MagicMock()
        resp.content = remaining[path].pop(0)
        return resp

    session = MagicMock()
    session.get.side_effect = get
    session.calls = calls
    return session


BASE = 'http://plex:32400'


class TestListSections:
    def test_all_movie_libraries_without_names(self):
        session = _session({'/library/sections': [SECTIONS_XML]})
        sections = list_sections(BASE, 'tok', session=session)
        assert [(s.key, s.title, s.type) for s in sections] == [('1', 'Scenes', 'movie')]
        assert sections[0].locations == ['/media/scenes', '/media/more']

    def test_named_libraries_in_given_order(self):
        session = _session({'/library/sections': [SECTIONS_XML]})
        xml = SECTIONS_XML.replace(b'</MediaContainer>',
                                   b'<Directory key="5" title="Clips" type="movie"/></MediaContainer>')
        session = _session({'/library/sections': [xml]})
        sections = list_sections(BASE, 'tok', names=['Clips', 'Scenes'], session=session)
        assert [s.title for s in sections] == ['Clips', 'Scenes']

    def test_unknown_and_unsupported_names_are_skipped(self):
        session = _session({'/library/sections': [SECTIONS_XML]})
        sections = list_sections(BASE, 'tok', names=['Nope', 'Music', 'Series', 'Scenes'], session=session)
        assert [s.title for s in sections] == ['Scenes']

    def test_tv_library_is_skipped_with_a_warning(self, monkeypatch):
        import plex.inventory as inventory
        warnings = []
        monkeypatch.setattr(inventory, 'log_warn', warnings.append)
        session = _session({'/library/sections': [SECTIONS_XML]})
        assert list_sections(BASE, 'tok', names=['Series'], session=session) == []
        assert any("'Series' is a TV library" in w for w in warnings)

    def test_token_goes_in_a_header(self):
        session = _session({'/library/sections': [SECTIONS_XML]})
        list_sections(BASE, 'secret', session=session)
        path, params, headers = session.calls[0]
        assert headers['X-Plex-Token'] == 'secret'
        assert 'secret' not in path and 'X-Plex-Token' not in params


class TestItemMetadata:
    def _video(self, xml):
        return ET.fromstring(xml)

    def test_full(self):
        v = self._video(
            '<Video studio="S" summary="Sum" year="2024" userRating="8.0">'
            '<Genre tag="g1"/><Genre tag="g2"/><Role tag="a1"/></Video>')
        assert item_metadata(v) == {
            'studio': 'S', 'performers': ['a1'], 'tags': ['g1', 'g2'],
            'details': 'Sum', 'date': '2024', 'rating100': 80}

    def test_date_falls_back_to_originally_available(self):
        v = self._video('<Video originallyAvailableAt="2024-05-01"/>')
        assert item_metadata(v) == {'date': '2024-05-01'}

    def test_empty(self):
        assert item_metadata(self._video('<Video title="x"/>')) == {}

    def test_bad_rating_ignored(self):
        assert item_metadata(self._video('<Video userRating="n/a"/>')) == {}


def _page(videos, total):
    body = ''.join(videos)
    return f'<MediaContainer size="{len(videos)}" totalSize="{total}">{body}</MediaContainer>'.encode()


def _video(key, *files, attrs=''):
    parts = ''.join(f'<Part file="{f}"/>' for f in files)
    return f'<Video ratingKey="{key}" key="/library/metadata/{key}" {attrs}><Media>{parts}</Media></Video>'


class TestIterFiles:
    def test_pages_through_a_library(self):
        session = _session({'/library/sections/1/all': [
            _page([_video(1, '/m/a.mp4'), _video(2, '/m/b.mp4')], 3),
            _page([_video(3, '/m/c.mp4')], 3),
        ]})
        section = PlexSection('1', 'Scenes', 'movie', ['/m'])
        files = list(iter_files(BASE, 'tok', [section], session=session, page_size=2))

        assert [(f.library, f.key, f.path) for f in files] == [
            ('Scenes', '/library/metadata/1', '/m/a.mp4'),
            ('Scenes', '/library/metadata/2', '/m/b.mp4'),
            ('Scenes', '/library/metadata/3', '/m/c.mp4'),
        ]
        starts = [c[1]['X-Plex-Container-Start'] for c in session.calls]
        assert starts == [0, 2]
        assert all(c[1]['type'] == 1 and 'unmatched' not in c[1] for c in session.calls)

    def test_show_library_is_not_listed(self):
        session = _session({})
        section = PlexSection('2', 'Series', 'show', ['/s'])
        assert list(iter_files(BASE, 'tok', [section], session=session)) == []
        assert session.calls == []

    def test_every_part_of_an_item_and_its_metadata(self):
        session = _session({'/library/sections/1/all': [
            _page([_video(1, '/m/a1.mp4', '/m/a2.mp4', attrs='studio="S"')], 1)]})
        section = PlexSection('1', 'Scenes', 'movie', [])
        files = list(iter_files(BASE, 'tok', [section], session=session))
        assert [f.path for f in files] == ['/m/a1.mp4', '/m/a2.mp4']
        assert all(f.metadata == {'studio': 'S'} for f in files)

    def test_unmatched_only(self):
        session = _session({'/library/sections/1/all': [_page([], 0)]})
        section = PlexSection('1', 'Scenes', 'movie', [])
        assert list(iter_files(BASE, 'tok', [section], unmatched_only=True, session=session)) == []
        assert session.calls[0][1]['unmatched'] == 1

    def test_stops_on_short_page_without_total(self):
        session = _session({'/library/sections/1/all': [
            b'<MediaContainer>' + _video(1, '/m/a.mp4').encode() + b'</MediaContainer>']})
        section = PlexSection('1', 'Scenes', 'movie', [])
        files = list(iter_files(BASE, 'tok', [section], session=session, page_size=5))
        assert len(files) == 1 and len(session.calls) == 1

    def test_http_errors_propagate(self):
        session = MagicMock()
        session.get.return_value.raise_for_status.side_effect = RuntimeError('401')
        with pytest.raises(RuntimeError):
            list(iter_files(BASE, 'tok', [PlexSection('1', 'S', 'movie', [])], session=session))


class TestListSectionsIgnoresCase:
    """plex_library names match Plex's titles the way plexapi's
    library.section() (the worker) does: ignoring case and spaces."""

    def test_case_and_spaces(self):
        xml = SECTIONS_XML.replace(b'</MediaContainer>',
                                   b'<Directory key="5" title="Clips" type="movie"/></MediaContainer>')
        session = _session({'/library/sections': [xml]})
        sections = list_sections(BASE, 'tok', names=[' scenes', 'CLIPS '], session=session)
        assert [s.title for s in sections] == ['Scenes', 'Clips']

    def test_same_library_named_twice(self):
        session = _session({'/library/sections': [SECTIONS_XML]})
        sections = list_sections(BASE, 'tok', names=['Scenes', 'scenes'], session=session)
        assert [s.title for s in sections] == ['Scenes']
