"""Performer photos: stash-box first, else an upload into Plex; never a photo Plex can't show."""

import hashlib
import io
import json
from unittest.mock import MagicMock

import pytest

from plex import performer_photos as pp
from plex.performer_photos import PerformerPhotos, prepare_photo

Image = pytest.importorskip('PIL.Image')


def jpeg(w=1200, h=1800, colour=(200, 50, 50)):
    buf = io.BytesIO()
    Image.new('RGB', (w, h), colour).save(buf, 'JPEG')
    return buf.getvalue()


def png_rgba(w=100, h=100):
    buf = io.BytesIO()
    Image.new('RGBA', (w, h), (255, 0, 0, 0)).save(buf, 'PNG')
    return buf.getvalue()


STASHDB = {'endpoint': 'https://stashdb.org/graphql', 'api_key': 'k1', 'name': 'StashDB'}
TPDB = {'endpoint': 'https://theporndb.net/graphql', 'api_key': 'k2', 'name': 'TPDB'}


class FakeServer:
    """Plex's photo transcoder: shows the addresses in `showable`."""

    def __init__(self, showable=()):
        self.showable = set(showable)
        self.checked = []
        self._session = MagicMock()
        self._session.get.side_effect = self._get

    def url(self, path, includeToken=False):
        return 'http://plex:32400' + path

    def _get(self, url, timeout=None):
        from urllib.parse import parse_qs, urlsplit
        target = parse_qs(urlsplit(url).query)['url'][0]
        self.checked.append(target)
        resp = MagicMock()
        ok = target in self.showable
        resp.status_code = 200 if ok else 404
        resp.headers = {'Content-Type': 'image/jpeg' if ok else 'text/html'}
        return resp


class Poster:
    def __init__(self, rating_key, selected=False):
        self.ratingKey = rating_key
        self.selected = selected


def plex_item(server, posters=None, rating_key=12345):
    item = MagicMock()
    item._server = server
    item.ratingKey = rating_key
    item.posters.return_value = posters if posters is not None else [Poster('upload://posters/scene', True)]
    return item


def stash(performers, boxes=(STASHDB, TPDB)):
    """A fake Stash GraphQL: the scene's performers and the stash-box list."""
    calls = []

    def gql(query, variables):
        calls.append(query)
        if 'stashBoxes' in query:
            return {'configuration': {'general': {'stashBoxes': list(boxes)}}}
        return {'findScene': {'performers': performers}}
    gql.calls = calls
    return gql


def performer(pid='2102', name='Jane Doe', image='http://stash/performer/2102/image?t=1', links=()):
    return {'id': pid, 'name': name, 'image_path': image,
            'stash_ids': [{'endpoint': e, 'stash_id': s} for e, s in links]}


def box_answers(photos):
    """A fake stash-box client: photos maps (endpoint, id) to an image URL."""
    calls = []

    def post(url, payload, headers, timeout):
        calls.append((url, payload['variables']['id'], headers))
        u = photos.get((url, payload['variables']['id']))
        return {'data': {'findPerformer': {'images': [{'url': u}] if u else []}}}
    post.calls = calls
    return post


def make(gql, post=None, data_dir=None, mode='auto', fetch=None, clock=lambda: 1000.0):
    return PerformerPhotos(gql, fetch or (lambda url: jpeg()), data_dir=data_dir, mode=mode,
                           post_json=post or box_answers({}), clock=clock)


IDENT = lambda n: n  # noqa: E731


class TestPreparePhoto:

    def test_shrinks_to_a_jpeg_within_600x900(self):
        out = Image.open(io.BytesIO(prepare_photo(jpeg(1200, 1800))))
        assert out.format == 'JPEG' and out.size == (600, 900)

    def test_transparent_png_is_flattened(self):
        out = Image.open(io.BytesIO(prepare_photo(png_rgba())))
        assert out.format == 'JPEG' and out.mode == 'RGB'

    @pytest.mark.parametrize('data', [b'', b'<html>not an image</html>'])
    def test_not_an_image(self, data):
        assert prepare_photo(data) is None


class TestPlexCanShow:

    def test_asks_plex_once_and_remembers(self):
        server = FakeServer({'https://cdn/a.jpg'})
        photos = make(stash([]))
        assert photos.plex_can_show(server, 'https://cdn/a.jpg') is True
        assert photos.plex_can_show(server, 'https://cdn/a.jpg') is True
        assert photos.plex_can_show(server, 'http://192.168.1.10:9999/p.jpg') is False
        assert server.checked == ['https://cdn/a.jpg', 'http://192.168.1.10:9999/p.jpg']

    def test_a_failed_check_is_not_remembered(self):
        server = FakeServer()
        server._session.get.side_effect = OSError('Plex is down')
        photos = make(stash([]))
        assert photos.plex_can_show(server, 'https://cdn/a.jpg') is False
        assert 'https://cdn/a.jpg' not in photos._cache['showable']

    def test_no_address(self):
        assert make(stash([])).plex_can_show(FakeServer(), None) is False


class TestChoose:

    def test_a_photo_plex_can_show_is_left_alone(self):
        server = FakeServer({'https://cdn/jane.jpg'})
        gql = stash([performer()])
        chosen = make(gql).choose(plex_item(server), 1, ['Jane Doe'], {'jane doe': 'https://cdn/jane.jpg'}, IDENT)
        assert chosen == {}
        assert gql.calls == []  # Stash isn't even asked

    def test_broken_photo_is_replaced_from_the_first_stash_box_in_stash_order(self):
        server = FakeServer({'https://cdn.stashdb/v.jpg', 'https://cdn.tpdb/v.jpg'})
        p = performer(links=[(TPDB['endpoint'], 't-1'), (STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn.stashdb/v.jpg',
                            (TPDB['endpoint'], 't-1'): 'https://cdn.tpdb/v.jpg'})
        item = plex_item(server)
        chosen = make(stash([p]), post).choose(
            item, 1, ['Jane Doe'], {'jane doe': 'http://192.168.1.20:9999/performer/2102/image'}, IDENT)
        assert chosen == {'Jane Doe': 'https://cdn.stashdb/v.jpg'}
        assert post.calls[0][:2] == (STASHDB['endpoint'], 's-1')
        assert post.calls[0][2] == {'ApiKey': 'k1'}
        item.uploadPoster.assert_not_called()

    def test_a_stash_box_photo_plex_cant_show_is_skipped(self):
        server = FakeServer({'https://cdn.tpdb/v.jpg'})
        p = performer(links=[(STASHDB['endpoint'], 's-1'), (TPDB['endpoint'], 't-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn.stashdb/blocked.jpg',
                            (TPDB['endpoint'], 't-1'): 'https://cdn.tpdb/v.jpg'})
        chosen = make(stash([p]), post).choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert chosen == {'Jane Doe': 'https://cdn.tpdb/v.jpg'}

    def test_endpoints_match_ignoring_case_and_trailing_slash(self):
        server = FakeServer({'https://cdn.stashdb/v.jpg'})
        p = performer(links=[('https://StashDB.org/graphql/', 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn.stashdb/v.jpg'})
        chosen = make(stash([p]), post).choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert chosen == {'Jane Doe': 'https://cdn.stashdb/v.jpg'}

    def test_without_a_stash_box_photo_the_stash_photo_is_uploaded(self):
        server = FakeServer()
        scene_poster = Poster('upload://posters/scene', True)
        item = plex_item(server, [scene_poster])
        fetched = []
        photos = make(stash([performer()]), fetch=lambda url: fetched.append(url) or jpeg())
        chosen = photos.choose(item, 1, ['Jane Doe'], {}, IDENT)

        uploaded = item.uploadPoster.call_args.kwargs['filepath'].getvalue()
        sha = hashlib.sha1(uploaded).hexdigest()
        assert chosen == {'Jane Doe': 'http://127.0.0.1:32400/library/metadata/12345/file?url='
                                       f'upload%3A%2F%2Fposters%2F{sha}'}
        assert Image.open(io.BytesIO(uploaded)).size == (600, 900)
        assert fetched == ['http://stash/performer/2102/image?t=1']
        # The scene keeps its own poster.
        item.setPoster.assert_called_once_with(scene_poster)

    def test_a_photo_already_uploaded_to_the_scene_is_not_uploaded_again(self):
        photo = prepare_photo(jpeg())
        ref = 'upload://posters/' + hashlib.sha1(photo).hexdigest()
        item = plex_item(FakeServer(), [Poster('upload://posters/scene', True), Poster(ref)])
        chosen = make(stash([performer()])).choose(item, 1, ['Jane Doe'], {}, IDENT)
        assert chosen['Jane Doe'].endswith(hashlib.sha1(photo).hexdigest())
        item.uploadPoster.assert_not_called()
        item.setPoster.assert_not_called()

    def test_stash_box_mode_never_uploads(self):
        item = plex_item(FakeServer())
        assert make(stash([performer()]), mode='stash-box').choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()

    def test_off_does_nothing(self):
        gql = stash([performer()])
        assert make(gql, mode='off').choose(plex_item(FakeServer()), 1, ['Jane Doe'], {}, IDENT) == {}
        assert gql.calls == []

    def test_no_upload_when_the_scene_has_no_poster_selected(self):
        item = plex_item(FakeServer(), [Poster('upload://posters/other')])
        assert make(stash([performer()])).choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()

    def test_no_upload_of_stashs_placeholder_silhouette(self):
        item = plex_item(FakeServer())
        p = performer(image='http://stash/performer/9/image?default=true')
        assert make(stash([p])).choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()

    def test_names_are_matched_through_canon_and_case(self):
        server = FakeServer({'https://cdn/v.jpg'})
        p = performer(name='  jane doe ', links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/v.jpg'})
        chosen = make(stash([p]), post).choose(plex_item(server), 1, ['Jane Doe'], {}, str.strip)
        assert chosen == {'Jane Doe': 'https://cdn/v.jpg'}

    def test_one_upload_per_performer_across_scenes(self):
        server = FakeServer()
        photos = make(stash([performer()]))
        first = plex_item(server, rating_key=1)
        url = photos.choose(first, 1, ['Jane Doe'], {}, IDENT)['Jane Doe']
        second = plex_item(server, rating_key=2)
        # Plex shows the first scene's copy, so the second scene reuses it.
        assert photos.choose(second, 2, ['Jane Doe'], {}, IDENT) == {'Jane Doe': url}
        second.uploadPoster.assert_not_called()

    def test_the_photo_already_set_is_not_returned(self):
        server = FakeServer({'https://cdn/v.jpg'})
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/v.jpg'})
        photos = make(stash([p]), post)
        photos.choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert photos.choose(plex_item(server), 1, ['Jane Doe'], {'jane doe': 'https://cdn/v.jpg'}, IDENT) == {}

    def test_an_unreachable_stash_box_is_skipped_for_the_rest_of_the_run(self):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append(url)
            raise OSError('timed out')
        a = performer('1', 'A', links=[(STASHDB['endpoint'], 's-1')])
        b = performer('2', 'B', links=[(STASHDB['endpoint'], 's-2')])
        photos = make(stash([a, b]), post, mode='stash-box')
        assert photos.choose(plex_item(FakeServer()), 1, ['A', 'B'], {}, IDENT) == {}
        assert calls == [STASHDB['endpoint']]
        assert photos._cache['stashbox'] == {}  # a failure is not remembered

    def test_a_refused_key_is_skipped_for_the_rest_of_the_run(self):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append(url)
            return {'errors': [{'message': 'not authorized'}], 'data': None}
        a = performer('1', 'A', links=[(STASHDB['endpoint'], 's-1')])
        b = performer('2', 'B', links=[(STASHDB['endpoint'], 's-2')])
        make(stash([a, b]), post, mode='stash-box').choose(plex_item(FakeServer()), 1, ['A', 'B'], {}, IDENT)
        assert calls == [STASHDB['endpoint']]

    def test_without_a_scene_id_nothing_is_looked_up(self):
        gql = stash([performer()])
        assert make(gql).choose(plex_item(FakeServer()), None, ['Jane Doe'], {}, IDENT) == {}
        assert gql.calls == []


class TestRemembering:

    def test_lookups_are_saved_and_reused(self, tmp_path):
        server = FakeServer({'https://cdn/v.jpg'})
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/v.jpg'})
        make(stash([p]), post, data_dir=str(tmp_path)).choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        saved = json.loads((tmp_path / 'performer_photos.json').read_text())
        assert saved['assigned'] == {'2102': 'https://cdn/v.jpg'}

        # A new run: no stash-box call, no new Plex check.
        post2 = box_answers({})
        server2 = FakeServer()
        chosen = make(stash([p]), post2, data_dir=str(tmp_path)).choose(plex_item(server2), 1, ['Jane Doe'], {}, IDENT)
        assert chosen == {'Jane Doe': 'https://cdn/v.jpg'}
        assert post2.calls == [] and server2.checked == []

    def test_old_answers_expire(self, tmp_path):
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({})
        make(stash([p]), post, data_dir=str(tmp_path), mode='stash-box').choose(
            plex_item(FakeServer()), 1, ['Jane Doe'], {}, IDENT)
        later = 1000.0 + pp.STASHBOX_EMPTY_TTL + 1
        post2 = box_answers({})
        make(stash([p]), post2, data_dir=str(tmp_path), mode='stash-box', clock=lambda: later).choose(
            plex_item(FakeServer()), 1, ['Jane Doe'], {}, IDENT)
        assert len(post2.calls) == 1

    def test_a_damaged_file_starts_afresh(self, tmp_path):
        (tmp_path / 'performer_photos.json').write_text('{not json')
        assert make(stash([]), data_dir=str(tmp_path))._cache['assigned'] == {}


# =============================================================================
# The worker
# =============================================================================

@pytest.fixture
def worker(mock_queue, mock_dlq, mock_config, tmp_path, mock_queue_manager):
    from worker.processor import SyncWorker
    mock_config.preserve_plex_edits = False
    mock_config.performer_photos = 'auto'
    w = SyncWorker(queue_manager=mock_queue_manager, dlq=mock_dlq, config=mock_config, data_dir=str(tmp_path))
    w._current_scene_id = 7
    return w


def actor(name, thumb=None):
    a = MagicMock()
    a.tag = name
    a.thumb = thumb
    return a


def sync(worker, item, names):
    from validation.errors import PartialSyncResult
    result = PartialSyncResult()
    reload = worker._sync_performers(item, {'performers': names}, result, False, [])
    return reload, result


class TestWorker:

    def test_new_photo_is_written_with_the_names(self, worker):
        item = MagicMock()
        item.actors = [actor('Jane Doe', 'http://192.168.1.20:9999/x')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos',
                      lambda it, names, current: {'Jane Doe': 'https://cdn/v.jpg'})
            reload, result = sync(worker, item, ['Jane Doe'])
        edits = item.edit.call_args.kwargs
        assert edits['actor[0].tag.tag'] == 'Jane Doe'
        assert edits['actor[0].tag.thumb'] == 'https://cdn/v.jpg'
        assert edits['actor.locked'] == 1
        assert reload is True and not result.has_warnings

    def test_existing_photos_are_sent_back_when_names_change(self, worker):
        item = MagicMock()
        item.actors = [actor('Jane Doe', 'https://cdn/v.jpg'), actor('Gone', 'https://cdn/g.jpg')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos', lambda it, names, current: {})
            sync(worker, item, ['Jane Doe', 'New One'])
        edits = item.edit.call_args.kwargs
        assert edits['actor[0].tag.thumb'] == 'https://cdn/v.jpg'
        assert 'actor[1].tag.thumb' not in edits
        assert edits['actor[1].tag.tag'] == 'New One'

    def test_nothing_written_when_names_and_photos_are_unchanged(self, worker):
        item = MagicMock()
        item.actors = [actor('Jane Doe', 'https://cdn/v.jpg')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos', lambda it, names, current: {})
            reload, _ = sync(worker, item, ['Jane Doe'])
        item.edit.assert_not_called()
        assert reload is False

    def test_a_photo_failure_never_stops_the_names(self, worker):
        item = MagicMock()
        item.actors = []
        with pytest.MonkeyPatch.context() as m:
            m.setattr('plex.performer_photos.PerformerPhotos.choose',
                      MagicMock(side_effect=RuntimeError('boom')))
            reload, _ = sync(worker, item, ['Jane Doe'])
        assert item.edit.call_args.kwargs['actor[0].tag.tag'] == 'Jane Doe'
        assert reload is True

    def test_off_never_builds_the_helper(self, worker):
        worker.config.performer_photos = 'off'
        assert worker._choose_performer_photos(MagicMock(), ['Jane Doe'], {}) == {}
        assert getattr(worker, '_performer_photos', None) is None

    def test_helper_gets_the_scene_and_current_photos(self, worker):
        seen = {}

        def choose(self, plex_item, scene_id, names, current, canon):
            seen.update(scene_id=scene_id, names=names, current=current, canon=canon('  Jane  '))
            return {}
        with pytest.MonkeyPatch.context() as m:
            m.setattr('plex.performer_photos.PerformerPhotos.choose', choose)
            worker._choose_performer_photos(MagicMock(), ['Jane Doe'], {'jane doe': 'x'})
        assert seen['scene_id'] == 7 and seen['names'] == ['Jane Doe']
        assert seen['current'] == {'jane doe': 'x'}
        assert seen['canon'] == 'Jane'


class TestSetting:

    def _config(self, **values):
        from validation.config import Stash2PlexConfig
        return Stash2PlexConfig(plex_url='http://plex:32400', plex_token='token-123456', **values)

    @pytest.mark.parametrize('raw, expected', [
        (None, 'auto'), ('', 'auto'), ('auto', 'auto'), (' Stash-Box ', 'stash-box'),
        ('stashbox', 'stash-box'), ('stash_box', 'stash-box'), ('OFF', 'off'),
    ])
    def test_values(self, raw, expected):
        assert self._config(performer_photos=raw).performer_photos == expected

    def test_default_is_auto(self):
        assert self._config().performer_photos == 'auto'

    def test_a_typo_warns_and_means_auto(self):
        from unittest.mock import patch
        with patch('validation.config.log_warn') as warn:
            assert self._config(performer_photos='sometimes').performer_photos == 'auto'
        assert "'sometimes'" in warn.call_args.args[0]
