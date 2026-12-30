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
    """Plex: its photo transcoder shows the addresses in `showable`; its
    libraries' performer lists hold `known` (name -> photo address)."""

    def __init__(self, showable=(), known=None):
        self.showable = set(showable)
        self.known = known or {}
        self.show_self = True
        self.show_prefix = None
        self._baseurl = 'http://plex:32400'
        self.checked = []
        self.queries = []
        self._session = MagicMock()
        self._session.get.side_effect = self._get

    def url(self, path, includeToken=False):
        assert includeToken is False, 'the token must not be in the address'
        return 'http://plex:32400' + path

    def _headers(self):
        return {'X-Plex-Token': 'secret-token'}

    def _get(self, url, headers=None, timeout=None):
        from urllib.parse import parse_qs, urlsplit
        assert headers == {'X-Plex-Token': 'secret-token'}
        target = parse_qs(urlsplit(url).query)['url'][0]
        self.checked.append(target)
        resp = MagicMock()
        ok = target in self.showable or bool(self.show_prefix and target.startswith(self.show_prefix)) or (self.show_self and target.startswith(('http://127.0.0.1', 'https://127.0.0.1')))
        resp.status_code = 200 if ok else 404
        resp.headers = {'Content-Type': 'image/jpeg' if ok else 'text/html'}
        return resp

    def query(self, path):
        import xml.etree.ElementTree as ET
        self.queries.append(path)
        root = ET.Element('MediaContainer')
        if path == '/library/sections':
            ET.SubElement(root, 'Directory', key='92', type='movie')
            ET.SubElement(root, 'Directory', key='5', type='artist')
        elif path == '/library/sections/92/actor':
            for name, thumb in self.known.items():
                ET.SubElement(root, 'Directory', title=name, thumb=thumb)
        else:
            raise AssertionError(path)
        return root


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

    def test_a_failed_check_is_unknown_and_not_remembered(self):
        server = FakeServer()
        server._session.get.side_effect = OSError('http://plex:32400/photo?X-Plex-Token=secret-token refused')
        photos = make(stash([]))
        with pytest.MonkeyPatch.context() as m:
            logged = []
            m.setattr(pp, 'log_debug', lambda msg: logged.append(msg))
            assert photos.plex_can_show(server, 'https://cdn/a.jpg') is None
        assert 'https://cdn/a.jpg' not in photos._cache['showable']
        assert logged and not any('secret-token' in m for m in logged)

    def test_a_plex_server_error_is_unknown(self):
        server = FakeServer()
        resp = MagicMock(status_code=503, headers={})
        server._session.get.side_effect = lambda url, headers=None, timeout=None: resp
        assert make(stash([])).plex_can_show(server, 'https://cdn/a.jpg') is None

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
        # Plex already holds the first scene's copy for her, and can show
        # it: the second scene keeps it (and sends it back with the names).
        current = {}
        assert photos.choose(second, 2, ['Jane Doe'], current, IDENT) == {}
        assert current == {'jane doe': url}
        second.uploadPoster.assert_not_called()

    def test_an_assigned_photo_is_reused_for_a_performer_without_one(self):
        server = FakeServer()
        photos = make(stash([performer()]))
        url = photos.choose(plex_item(server, rating_key=1), 1, ['Jane Doe'], {}, IDENT)['Jane Doe']
        photos._server_photos = {}  # as if Plex's lists didn't have her
        second = plex_item(server, rating_key=2)
        assert photos.choose(second, 2, ['Jane Doe'], {}, IDENT) == {'Jane Doe': url}
        second.uploadPoster.assert_not_called()

    def test_the_photo_already_set_is_not_returned(self):
        server = FakeServer({'https://cdn/v.jpg'})
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/v.jpg'})
        photos = make(stash([p]), post)
        photos.choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert photos.choose(plex_item(server), 1, ['Jane Doe'], {'jane doe': 'https://cdn/v.jpg'}, IDENT) == {}

    def test_a_site_failing_repeatedly_is_skipped_for_the_rest_of_the_run(self):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append(url)
            raise OSError('timed out')
        ps = [performer(str(i), f'P{i}', links=[(STASHDB['endpoint'], f's-{i}')]) for i in range(5)]
        photos = make(stash(ps), post, mode='stash-box')
        assert photos.choose(plex_item(FakeServer()), 1, [p['name'] for p in ps], {}, IDENT) == {}
        assert calls == [STASHDB['endpoint']] * pp.SITE_FAILURE_LIMIT
        assert photos._cache['stashbox'] == {}  # a failure is not remembered

    def test_one_slow_answer_does_not_make_the_site_skipped(self):
        answers = [OSError('timed out'), None, None]

        def post(url, payload, headers, timeout):
            a = answers.pop(0)
            if a:
                raise a
            return {'data': {'findPerformer': {'images': [{'url': 'https://cdn/' + payload['variables']['id']}]}}}
        ps = [performer(str(i), f'P{i}', links=[(STASHDB['endpoint'], f's-{i}')]) for i in range(3)]
        server = FakeServer({'https://cdn/s-1', 'https://cdn/s-2'})
        chosen = make(stash(ps), post, mode='stash-box').choose(plex_item(server), 1, ['P0', 'P1', 'P2'], {}, IDENT)
        assert chosen == {'P1': 'https://cdn/s-1', 'P2': 'https://cdn/s-2'}

    def test_no_upload_when_a_linked_site_did_not_answer(self):
        def post(url, payload, headers, timeout):
            raise OSError('timed out')
        item = plex_item(FakeServer())
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        photos = make(stash([p]), post)
        assert photos.choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()
        assert photos._cache['assigned'] == {}

    def test_no_upload_when_stash_box_list_could_not_be_read(self):
        def gql(query, variables):
            if 'stashBoxes' in query:
                raise OSError('Stash busy')
            return {'findScene': {'performers': [performer(links=[(STASHDB['endpoint'], 's-1')])]}}
        item = plex_item(FakeServer())
        assert make(gql).choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()

    def test_no_upload_when_plex_could_not_check_the_site_photo(self):
        server = FakeServer()
        real = server._get

        def get(url, headers=None, timeout=None):
            if 'cdn.stashdb' in url:
                raise OSError('timed out')
            return real(url, headers=headers, timeout=timeout)
        server._session.get.side_effect = get
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn.stashdb/v.jpg'})
        item = plex_item(server)
        assert make(stash([p]), post).choose(item, 1, ['Jane Doe'], {}, IDENT) == {}
        item.uploadPoster.assert_not_called()

    def test_a_performer_plex_cant_check_is_left_alone(self):
        server = FakeServer()
        server._session.get.side_effect = OSError('Plex is down')
        gql = stash([performer()])
        assert make(gql).choose(plex_item(server), 1, ['Jane Doe'], {'jane doe': 'https://x/v.jpg'}, IDENT) == {}
        assert not any('findScene' in q for q in gql.calls)

    def test_photo_held_elsewhere_in_plex_is_kept_and_reported(self):
        server = FakeServer({'https://cdn/v.jpg'}, known={'Jane Doe': 'https://cdn/v.jpg'})
        gql = stash([performer()])
        current = {}
        assert make(gql).choose(plex_item(server), 1, ['Jane Doe'], current, IDENT) == {}
        assert current == {'jane doe': 'https://cdn/v.jpg'}  # so it is sent back
        assert not any('findScene' in q for q in gql.calls)

    def test_broken_photo_held_elsewhere_is_replaced(self):
        server = FakeServer({'https://cdn/v.jpg'}, known={'Jane Doe': 'http://192.168.1.10:9999/p/1'})
        p = performer(links=[(STASHDB['endpoint'], 's-1')])
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/v.jpg'})
        chosen = make(stash([p]), post).choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert chosen == {'Jane Doe': 'https://cdn/v.jpg'}

    def test_performer_lists_are_read_once_per_run(self):
        server = FakeServer({'https://cdn/a.jpg'}, known={'A': 'https://cdn/a.jpg'})
        photos = make(stash([]))
        photos.choose(plex_item(server), 1, ['A'], {}, IDENT)
        photos.choose(plex_item(server), 2, ['A'], {}, IDENT)
        assert server.queries == ['/library/sections', '/library/sections/92/actor']

    def test_a_refused_key_is_skipped_for_the_rest_of_the_run(self):
        calls = []

        def post(url, payload, headers, timeout):
            calls.append(url)
            return {'errors': [{'message': 'not authorized'}], 'data': None}
        a = performer('1', 'A', links=[(STASHDB['endpoint'], 's-1')])
        b = performer('2', 'B', links=[(STASHDB['endpoint'], 's-2')])
        make(stash([a, b]), post, mode='stash-box').choose(plex_item(FakeServer()), 1, ['A', 'B'], {}, IDENT)
        assert calls == [STASHDB['endpoint']]

    def test_a_failed_swap_back_is_retried(self):
        scene_poster = Poster('upload://posters/scene', True)
        item = plex_item(FakeServer(), [scene_poster])
        item.setPoster.side_effect = [OSError('timed out'), None]
        assert make(stash([performer()])).choose(item, 1, ['Jane Doe'], {}, IDENT)
        assert item.setPoster.call_count == 2

    def test_a_performer_photo_left_as_the_scene_poster_is_repaired(self, tmp_path):
        photo = prepare_photo(jpeg())
        ref = 'upload://posters/' + hashlib.sha1(photo).hexdigest()
        # A run where the swap back failed twice: the upload is remembered.
        first = plex_item(FakeServer(), [Poster('upload://posters/scene', True)])
        first.setPoster.side_effect = OSError('timed out')
        with pytest.raises(OSError):
            make(stash([performer()]), data_dir=str(tmp_path)).choose(first, 1, ['Jane Doe'], {}, IDENT)
        # Next run: Plex now has the performer photo selected as the poster.
        scene_poster = Poster('upload://posters/scene')
        item = plex_item(FakeServer(), [scene_poster, Poster(ref, True)])
        url = make(stash([performer()]), data_dir=str(tmp_path)).choose(item, 1, ['Jane Doe'], {}, IDENT)
        item.setPoster.assert_called_once_with(scene_poster)
        item.uploadPoster.assert_not_called()
        assert url['Jane Doe'].endswith(hashlib.sha1(photo).hexdigest())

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

    @pytest.mark.parametrize('content', ['{not json', 'null', '[]', '"text"'])
    def test_a_damaged_file_starts_afresh(self, tmp_path, content):
        (tmp_path / 'performer_photos.json').write_text(content)
        assert make(stash([]), data_dir=str(tmp_path))._cache['assigned'] == {}

    def test_wrongly_shaped_entries_are_dropped(self, tmp_path):
        (tmp_path / 'performer_photos.json').write_text(json.dumps({
            'showable': {'u': True, 'v': {'ok': True, 'at': 1000.0}},
            'stashbox': [], 'assigned': {'1': 5, '2': 'https://x'}, 'uploads': ['a', 3]}))
        photos = make(stash([]), data_dir=str(tmp_path))
        assert photos._cache == {'showable': {'v': {'ok': True, 'at': 1000.0}}, 'stashbox': {},
                                 'assigned': {'2': 'https://x'}, 'uploads': ['a']}
        assert photos.plex_can_show(FakeServer(), 'v') is True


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

    def test_only_http_photos_are_sent_back(self, worker):
        item = MagicMock()
        item.actors = [actor('A', '/library/metadata/1/thumb/2'), actor('B', 'upload://x')]
        with pytest.MonkeyPatch.context() as m:
            seen = {}
            m.setattr(worker, '_choose_performer_photos',
                      lambda it, names, current: seen.update(current) or {})
            sync(worker, item, ['A', 'B', 'C'])
        assert seen == {}
        assert not any(k.endswith('.thumb') for k in item.edit.call_args.kwargs)

    def test_names_differing_only_in_case_are_the_same_performer(self, worker):
        item = MagicMock()
        item.actors = [actor('jane doe', 'https://cdn/j.jpg')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos', lambda it, names, current: {})
            reload, _ = sync(worker, item, ['Jane Doe', 'JANE DOE'])
        item.edit.assert_not_called()
        assert reload is False

    def test_preserve_mode_keeps_the_list_and_fixes_photos(self, worker):
        worker.config.preserve_plex_edits = True
        item = MagicMock()
        item.actors = [actor('Plex Name', 'http://192.168.1.10:9999/p/1'), actor('Other', 'https://cdn/o.jpg')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos',
                      lambda it, names, current: {'Plex Name': 'https://cdn/p.jpg'} if names == ['Plex Name', 'Other'] else {})
            reload, result = sync(worker, item, ['Stash Name'])
        edits = item.edit.call_args.kwargs
        assert edits['actor[0].tag.tag'] == 'Plex Name' and edits['actor[0].tag.thumb'] == 'https://cdn/p.jpg'
        assert edits['actor[1].tag.tag'] == 'Other' and edits['actor[1].tag.thumb'] == 'https://cdn/o.jpg'
        assert 'actor[].tag.tag-' not in edits
        assert reload is True and not result.has_warnings

    def test_preserve_mode_queues_thumb_verification(self, worker):
        from validation.errors import PartialSyncResult
        worker.config.preserve_plex_edits = True
        item = MagicMock()
        item.actors = [actor('Plex Name', 'http://192.168.1.10:9999/performer/1/image?apikey=secret')]
        pending = []
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos',
                      lambda it, names, current: {'Plex Name': 'https://cdn/p.jpg'})
            reload = worker._sync_performers(item, {'performers': ['Stash Name']}, PartialSyncResult(), False, pending)
        assert reload is True
        assert len(pending) == 1
        assert pending[0]['thumbs'] == {'Plex Name': 'https://cdn/p.jpg'}
        assert pending[0]['retry_edits']['actor[0].tag.thumb'] == 'https://cdn/p.jpg'

    def test_preserve_mode_with_nothing_to_fix_writes_nothing(self, worker):
        worker.config.preserve_plex_edits = True
        item = MagicMock()
        item.actors = [actor('Plex Name', 'https://cdn/p.jpg')]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_choose_performer_photos', lambda it, names, current: {})
            reload, _ = sync(worker, item, ['Stash Name'])
        item.edit.assert_not_called()
        assert reload is False

    def test_performers_are_synced_after_the_poster(self, worker):
        order = []
        worker.config.sync_master = True
        worker.config.sync_performers = True
        worker.config.sync_poster = True
        worker.config.sync_background = True
        worker.config.sync_tags = False
        worker.config.sync_collection = False
        item = MagicMock()
        item.thumb = None
        item.art = None
        with pytest.MonkeyPatch.context() as m:
            m.setattr(worker, '_build_core_edits', lambda it, data: {})
            m.setattr(worker, '_upload_image', lambda it, url, fn, field, *a, **k: order.append(field))
            m.setattr(worker, '_sync_performers', lambda *a: order.append('performers') or False)
            worker._update_metadata(item, {'performers': ['A'], 'poster_url': 'p', 'background_url': 'b'})
        assert order == ['poster', 'background', 'performers']

    def test_a_photo_failure_never_stops_the_names(self, worker):
        item = MagicMock()
        item.actors = []
        with pytest.MonkeyPatch.context() as m:
            m.setattr('plex.performer_photos.PerformerPhotos.choose',
                      MagicMock(side_effect=RuntimeError('boom')))
            reload, _ = sync(worker, item, ['Jane Doe'])
        assert item.edit.call_args.kwargs['actor[0].tag.tag'] == 'Jane Doe'
        assert reload is True

    def test_off_sends_back_photos_plex_holds_but_changes_none(self, worker):
        worker.config.performer_photos = 'off'
        item = MagicMock()
        item._server = FakeServer(known={'New One': 'https://cdn/n.jpg'})
        current = {'kept': 'https://cdn/k.jpg'}
        assert worker._choose_performer_photos(item, ['Kept', 'New One'], current) == {}
        assert current == {'kept': 'https://cdn/k.jpg', 'new one': 'https://cdn/n.jpg'}
        assert item._server.checked == []  # nothing checked or changed

    def test_off_with_every_performer_known_asks_plex_nothing(self, worker):
        worker.config.performer_photos = 'off'
        item = MagicMock()
        item._server = FakeServer()
        assert worker._choose_performer_photos(item, ['Kept'], {'kept': 'https://cdn/k.jpg'}) == {}
        assert item._server.queries == []

    def test_an_unknown_mode_does_nothing(self, worker):
        worker.config.performer_photos = MagicMock()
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


class TestDefects:

    def test_disambiguation_distinguishes_same_named_performers(self):
        a = performer('1', 'Mike', links=[(STASHDB['endpoint'], 's-1')])
        b = performer('2', 'Mike', links=[(STASHDB['endpoint'], 's-2')])
        a['disambiguation'], b['disambiguation'] = 'tall', 'short'
        post = box_answers({(STASHDB['endpoint'], 's-1'): 'https://cdn/1.jpg',
                            (STASHDB['endpoint'], 's-2'): 'https://cdn/2.jpg'})
        server = FakeServer({'https://cdn/1.jpg', 'https://cdn/2.jpg'})
        photos = make(stash([a, b]), post, mode='stash-box')
        photos.include_disambiguation = True
        chosen = photos.choose(plex_item(server), 1, ['Mike (tall)', 'Mike (short)'], {}, IDENT)
        assert chosen == {'Mike (tall)': 'https://cdn/1.jpg', 'Mike (short)': 'https://cdn/2.jpg'}

    def test_disambiguation_flag_and_query(self):
        assert PerformerPhotos(None, None, include_disambiguation=1).include_disambiguation is True
        assert make(stash([])).include_disambiguation is False
        assert 'disambiguation' in pp._SCENE_PERFORMERS_QUERY
        assert pp._format_performer_name({'name': 'A', 'disambiguation': ''}, True) == 'A'

    def test_upload_url_uses_plex_port_when_different(self):
        server = FakeServer()
        server._baseurl = 'https://plex.local:9443'
        server.show_self = False
        server.show_prefix = 'https://127.0.0.1:9443'
        chosen = make(stash([performer()])).choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT)
        assert chosen['Jane Doe'].startswith('https://127.0.0.1:9443/')

    def test_upload_not_used_when_plex_cannot_show_it(self):
        server = FakeServer()
        server.show_self = False
        photos = make(stash([performer()]))
        assert photos.choose(plex_item(server), 1, ['Jane Doe'], {}, IDENT) == {}
        assert photos._cache['assigned'] == {}
        assert not any(v.get('ok') for k, v in photos._cache['showable'].items() if '127.0.0.1' in k)

    def test_a_skipped_site_does_not_block_the_upload_fallback(self):
        def post(url, payload, headers, timeout):
            return {'errors': [{'message': 'not authorized'}], 'data': None}
        a = performer('1', 'A', links=[(STASHDB['endpoint'], 's-1')])
        item = plex_item(FakeServer())
        chosen = make(stash([a]), post).choose(item, 1, ['A'], {}, IDENT)
        assert 'A' in chosen
        item.uploadPoster.assert_called_once()

    def test_invalidate_assigned(self, tmp_path):
        photos = make(stash([]), data_dir=str(tmp_path))
        photos._cache['assigned']['7'] = 'https://cdn/x.jpg'
        photos._cache['showable']['https://cdn/x.jpg'] = {'ok': True, 'at': 1000.0}
        photos._server_photos = {'jane': 'https://cdn/x.jpg'}
        photos.invalidate_assigned('Jane', pid='7')
        assert photos._cache['assigned'] == {}
        assert 'https://cdn/x.jpg' not in photos._cache['showable']
        assert photos._server_photos == {}
        assert json.load(open(tmp_path / 'performer_photos.json'))['assigned'] == {}


class TestLegacyStashUrls:

    @pytest.mark.parametrize('url, expected', [
        ('http://plex2.nomorestars.com:9999/performer/765/image?t=1759808685&apikey=secret', True),
        ('http://192.168.1.20:9999/performer/42/image', True),
        ('https://media.example.com/stash/performer/42/image/', True),
        ('https://example.com/img?ApiKey=abc', True),
        ('https://stashdb.org/images/62087964-f437-45cc-b89d-ff25b1a5525e', False),
        ('http://127.0.0.1:32400/library/metadata/12345/file?url=upload%3A%2F%2Fposters%2Fabc', False),
        ('', False),
        (None, False),
    ])
    def test_is_stash_performer_url(self, url, expected):
        assert pp._is_stash_performer_url(url) is expected

    def test_legacy_stash_url_that_plex_transcodes_is_still_replaced(self, tmp_path):
        legacy = 'http://plex2.nomorestars.com:9999/performer/765/image?t=1759808685&apikey=secret'
        stashdb_url = 'https://stashdb.org/images/8f1d1567-d77a-48a9-a4ab-1f5a477d81ca'
        server = FakeServer({legacy, stashdb_url})
        p = performer('765', 'Natasha Nice', links=[(STASHDB['endpoint'], 's-765')])
        post = box_answers({(STASHDB['endpoint'], 's-765'): stashdb_url})
        photos = make(stash([p]), post, data_dir=str(tmp_path))
        chosen = photos.choose(plex_item(server), 1, ['Natasha Nice'], {'natasha nice': legacy}, IDENT)
        assert chosen == {'Natasha Nice': stashdb_url}
        assert legacy not in server.checked
        saved = json.loads((tmp_path / 'performer_photos.json').read_text())
        assert 'apikey=' not in json.dumps(saved)
        assert legacy not in saved['showable']

    def test_cached_legacy_stash_urls_are_purged_on_load_and_save(self, tmp_path):
        legacy = 'http://plex2.nomorestars.com:9999/performer/765/image?t=1&apikey=secret'
        stashdb_url = 'https://stashdb.org/images/8f1d1567-d77a-48a9-a4ab-1f5a477d81ca'
        (tmp_path / 'performer_photos.json').write_text(json.dumps({
            'showable': {legacy: {'ok': True, 'at': 1000.0}},
            'stashbox': {},
            'assigned': {'765': legacy},
            'uploads': [],
        }))
        server = FakeServer({legacy, stashdb_url})
        p = performer('765', 'Natasha Nice', links=[(STASHDB['endpoint'], 's-765')])
        post = box_answers({(STASHDB['endpoint'], 's-765'): stashdb_url})
        photos = make(stash([p]), post, data_dir=str(tmp_path), clock=lambda: 1001.0)
        assert photos._cache['showable'] == {}
        assert photos._cache['assigned'] == {}
        chosen = photos.choose(plex_item(server), 1, ['Natasha Nice'], {'natasha nice': legacy}, IDENT)
        assert chosen == {'Natasha Nice': stashdb_url}
        saved = json.loads((tmp_path / 'performer_photos.json').read_text())
        assert saved['assigned'] == {'765': stashdb_url}
        assert legacy not in saved['showable']
