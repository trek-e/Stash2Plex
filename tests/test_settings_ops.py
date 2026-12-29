"""Tests for the settings window's operations (plex/settings_ops.py)."""

import io
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from plex import settings_ops
from plex.settings_ops import SettingsOpError, run
from shared_lib.prefix_path_map import suggest_prefix_mapping


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.exceptions.HTTPError(f"{self.status_code}")
            error.response = self
            raise error


def container(**fields):
    return FakeResponse(body={'MediaContainer': fields})


SECTIONS = container(Directory=[
    {'key': 1, 'title': 'Movies', 'type': 'movie', 'agent': 'tv.plex.agents.nfo.movie',
     'scanner': 'Plex Movie', 'Location': [{'id': 1, 'path': '/mnt/a/Movies'}]},
    {'key': 2, 'title': 'Shows', 'type': 'show', 'agent': 'tv.plex.agents.series',
     'scanner': 'Plex TV Series', 'Location': [{'id': 2, 'path': '/mnt/a/Shows'}]},
    {'key': 3, 'title': 'Music', 'type': 'artist', 'Location': []},
])


def item(path):
    return {'Media': [{'Part': [{'file': path}]}]}


# =============================================================================
# shared_lib.prefix_path_map.suggest_prefix_mapping
# =============================================================================

class TestSuggestPrefixMapping:

    @pytest.mark.parametrize('stash, plex, rule', [
        ('/data/Site/Kink/a.mp4', '/mnt/media1/Site/Kink/a.mp4', '/mnt/media1=>/data'),
        ('/data/site/kink/A.mp4', '/mnt/p/Site/Kink/a.mp4', '/mnt/p=>/data'),
        ('/media2/Site/x/a.mp4', '/mnt/media2/Site/x/a.mp4', '/mnt/media2=>/media2'),
        ('/data/x/a.mp4', 'D:\\Media\\x\\a.mp4', 'D:/Media=>/data'),
        ('C:\\Media\\x\\a.mp4', '/mnt/m/x/a.mp4', '/mnt/m=>C:/Media'),
        ('/data/media/a/f.mp4', '/media/a/f.mp4', '/media=>/data/media'),
        ('/mnt/user/media/Show/S1/f.mp4', '/media/Show/S1/f.mp4', '/media=>/mnt/user/media'),
    ])
    def test_rule(self, stash, plex, rule):
        assert suggest_prefix_mapping(stash, plex) == rule

    @pytest.mark.parametrize('stash, plex', [
        ('/data/one/a.mp4', '/mnt/two/a.mp4'),
        ('/data/x/a.mp4', '/data/x/a.mp4'),
        ('/x/a.mp4', '/mnt/x/a.mp4'),
        ('/data/x/a.mp4', '/data/x/b.mp4'),
    ])
    def test_no_rule(self, stash, plex):
        assert suggest_prefix_mapping(stash, plex) is None


# =============================================================================
# Operations
# =============================================================================

class TestSchema:

    def test_defaults_by_the_names_stash_stores(self):
        result = run('schema', {})
        defaults = result['defaults']
        assert defaults['sync_master'] is True
        assert defaults['strict_matching'] is True
        assert defaults['reconcile_interval'] == 'never'
        # Stored as connect_timeout, read through an alias.
        assert defaults['connect_timeout'] == defaults['plex_connect_timeout'] == 5.0
        assert 'plex_url' not in defaults  # required, no default
        json.dumps(result)  # must be sendable as it is

    def test_choices(self):
        assert run('schema', {})['choices']['reconcile_scope'] == ['all', '24h', '7days']


class TestProbe:

    def test_reachable_and_unreachable_addresses(self):
        def get(url, **kwargs):
            if url.startswith('http://good'):
                assert kwargs['headers']['X-Plex-Token'] == 'tok'
                return container(friendlyName='Home Server', version='1.43', machineIdentifier='abc')
            if url.startswith('http://refused'):
                raise requests.exceptions.ConnectionError('refused')
            if url.startswith('http://slow'):
                raise requests.exceptions.ConnectTimeout('slow')
            if url.startswith('https://cert'):
                raise requests.exceptions.SSLError('bad cert')
            return FakeResponse(401)

        with patch('requests.get', side_effect=get):
            result = run('probe', {'urls': ['good:32400', 'http://refused:32400', 'http://slow:1',
                                            'https://cert:1', 'http://badtoken:1', 'good:32400'],
                                   'token': 'tok'})
        by_url = {r['url']: r for r in result['results']}
        assert len(result['results']) == 5  # duplicates dropped
        good = by_url['http://good:32400']
        assert good['ok'] and good['name'] == 'Home Server' and good['version'] == '1.43'
        assert isinstance(good['ms'], int)
        assert by_url['http://refused:32400']['error'] == 'could not connect'
        assert by_url['http://slow:1']['error'] == 'timed out'
        assert by_url['https://cert:1']['error'] == 'certificate not accepted'
        assert by_url['http://badtoken:1']['error'] == 'Plex did not accept the token'

    def test_single_url_argument(self):
        with patch('requests.get', return_value=container(friendlyName='X', machineIdentifier='m')) as get:
            result = run('probe', {'url': 'http://plex:32400/', 'token': 't'})
        assert result['results'][0]['url'] == 'http://plex:32400'
        assert get.call_args.args[0] == 'http://plex:32400/'

    def test_needs_an_address(self):
        with pytest.raises(SettingsOpError, match='No Plex server address'):
            run('probe', {'urls': ['', None]})

    def test_server_error_is_described(self):
        with patch('requests.get', return_value=FakeResponse(500)):
            result = run('probe', {'urls': ['http://plex:1'], 'token': 't'})
        assert result['results'][0]['error'] == 'HTTP 500'


class TestProbeRequiresPlex:
    def test_json_that_is_not_plex(self):
        with patch('requests.get', return_value=FakeResponse(body={'status': 'ok'})):
            result = run('probe', {'urls': ['http://other:8080'], 'token': 't'})
        assert result['results'][0] == {'url': 'http://other:8080', 'ok': False, 'error': 'not a Plex server'}

    def test_answer_that_is_not_a_json_object(self):
        with patch('requests.get', return_value=FakeResponse(body=['x'])):
            result = run('probe', {'urls': ['http://other:8080'], 'token': 't'})
        assert result['results'][0]['ok'] is False
        assert 'not a Plex server' in result['results'][0]['error']


class TestLibraries:

    def test_lists_libraries_with_folders(self):
        with patch('requests.get', return_value=SECTIONS) as get:
            result = run('libraries', {'url': 'plex:32400', 'token': 't'})
        assert get.call_args.args[0] == 'http://plex:32400/library/sections'
        assert result['libraries'][0] == {
            'key': '1', 'title': 'Movies', 'type': 'movie', 'agent': 'tv.plex.agents.nfo.movie',
            'scanner': 'Plex Movie', 'locations': ['/mnt/a/Movies']}
        assert [lib['title'] for lib in result['libraries']] == ['Movies', 'Shows', 'Music']

    @pytest.mark.parametrize('args, message', [
        ({'token': 't'}, 'No Plex server address'),
        ({'url': 'plex'}, 'No Plex token'),
    ])
    def test_needs_address_and_token(self, args, message):
        with pytest.raises(SettingsOpError, match=message):
            run('libraries', args)

    def test_failure_is_explained(self):
        with patch('requests.get', side_effect=requests.exceptions.ConnectionError('x')):
            with pytest.raises(SettingsOpError, match='Could not list libraries: could not connect'):
                run('libraries', {'url': 'plex', 'token': 't'})


class TestDetectPathMap:

    PLEX_FILES = {
        '1': ['/mnt/media1/Site/Kink/a.mp4', '/mnt/media1/Site/Kink/b.mp4',
              '/mnt/media2/Other/c.mp4'],
        '2': ['/shared/Show/S01/e1.mkv'],
    }

    def plex(self, url, headers=None, params=None, timeout=None, **kwargs):
        if url.endswith('/library/sections'):
            return SECTIONS
        key = url.split('/library/sections/')[1].split('/')[0]
        files = self.PLEX_FILES[key]
        assert params['type'] == {'1': 1, '2': 4}[key]
        if params['X-Plex-Container-Size'] == 0:
            return container(totalSize=len(files))
        return container(Metadata=[item(files[params['X-Plex-Container-Start']])])

    STASH = {
        'a.mp4': ['/data/Site/Kink/a.mp4', '/data/Elsewhere/a.mp4x'],
        'b.mp4': ['/data/Site/Kink/b.mp4'],
        'c.mp4': ['/media2/Other/c.mp4'],
        'e1.mkv': ['/shared/Show/S01/e1.mkv'],
    }

    def stash_gql(self, query, variables=None):
        criterion = variables['f']['path']
        assert criterion['modifier'] == 'INCLUDES'
        assert criterion['value'].startswith('"') and criterion['value'].endswith('"')
        name = criterion['value'][1:-1]
        paths = self.STASH.get(name, [])
        return {'findScenes': {'scenes': [{'files': [{'path': p}]} for p in paths]}}

    def test_rules_from_files_found_in_both(self):
        with patch('requests.get', side_effect=self.plex):
            result = run('detect_path_map', {'url': 'plex', 'token': 't', 'samples': 3}, stash_gql=self.stash_gql)
        assert result['sampled'] == 4
        assert result['same'] == 1
        assert result['not_in_stash'] == 0
        assert [(r['rule'], r['count']) for r in result['rules']] == [
            ('/mnt/media1=>/data', 2), ('/mnt/media2=>/media2', 1)]
        assert result['rules'][0]['example'] == {
            'plex': '/mnt/media1/Site/Kink/a.mp4', 'stash': '/data/Site/Kink/a.mp4'}

    def test_only_the_chosen_libraries(self):
        with patch('requests.get', side_effect=self.plex) as get:
            result = run('detect_path_map', {'url': 'plex', 'token': 't', 'libraries': ['shows']},
                         stash_gql=self.stash_gql)
        assert result['sampled'] == 1 and result['same'] == 1 and result['rules'] == []
        assert not any('/sections/1/' in c.args[0] for c in get.call_args_list)

    def test_files_not_in_stash_and_failed_lookups_are_told_apart(self):
        def gql(query, variables=None):
            if variables['f']['path']['value'] == '"a.mp4"':
                raise RuntimeError('Stash down')
            return {'findScenes': {'scenes': []}}
        with patch('requests.get', side_effect=self.plex):
            result = run('detect_path_map', {'url': 'plex', 'token': 't'}, stash_gql=gql)
        assert result['not_in_stash'] == 3 and result['lookup_failed'] == 1
        assert result['rules'] == []

    def test_every_lookup_failing_is_an_error(self):
        def gql(query, variables=None):
            raise RuntimeError('connection refused')
        with patch('requests.get', side_effect=self.plex):
            with pytest.raises(SettingsOpError, match='Could not search Stash'):
                run('detect_path_map', {'url': 'plex', 'token': 't'}, stash_gql=gql)

    def test_same_name_in_two_stash_folders_takes_the_longest_shared_tail(self):
        self.PLEX_FILES = {'1': ['/media/library/x/f.mp4'], '2': []}
        self.STASH = {'f.mp4': ['/data/incoming/y/f.mp4', '/data/library/x/f.mp4']}
        with patch('requests.get', side_effect=self.plex):
            result = run('detect_path_map', {'url': 'plex', 'token': 't'}, stash_gql=self.stash_gql)
        assert [r['rule'] for r in result['rules']] == ['/media=>/data']

    def test_equally_good_candidates_with_different_rules_are_unclear(self):
        self.PLEX_FILES = {'1': ['/media/x/f.mp4'], '2': []}
        self.STASH = {'f.mp4': ['/data/x/f.mp4', '/other/x/f.mp4']}
        with patch('requests.get', side_effect=self.plex):
            result = run('detect_path_map', {'url': 'plex', 'token': 't'}, stash_gql=self.stash_gql)
        assert result['unclear'] == 1 and result['rules'] == []

    def test_spread_through_the_library(self):
        self.PLEX_FILES = {'1': [f'/mnt/p/x/{i}.mp4' for i in range(9)], '2': []}
        with patch('requests.get', side_effect=self.plex) as get:
            run('detect_path_map', {'url': 'plex', 'token': 't', 'samples': 3}, stash_gql=self.stash_gql)
        starts = [c.kwargs['params']['X-Plex-Container-Start'] for c in get.call_args_list
                  if (c.kwargs.get('params') or {}).get('X-Plex-Container-Size') == 1]
        assert starts == [0, 3, 6]

    def test_names_are_searched_as_one_phrase(self):
        from plex.settings_ops import _exact_name_filter
        assert _exact_name_filter('A b [1080p].mp4') == {'value': '"A b [1080p].mp4"', 'modifier': 'INCLUDES'}
        quoted = _exact_name_filter('Say "hi" (x).mp4')
        assert quoted['modifier'] == 'MATCHES_REGEX'
        import re
        assert re.search(quoted['value'], '/data/x/Say "hi" (x).mp4')
        assert not re.search(quoted['value'], '/data/x/OK Say "hi" (x).mp4')

    def test_no_libraries_to_look_in(self):
        with patch('requests.get', side_effect=self.plex):
            with pytest.raises(SettingsOpError, match='No movie or TV libraries'):
                run('detect_path_map', {'url': 'plex', 'token': 't', 'libraries': ['Music']},
                    stash_gql=self.stash_gql)

    def test_empty_libraries(self):
        self.PLEX_FILES = {'1': [], '2': []}
        with patch('requests.get', side_effect=self.plex):
            with pytest.raises(SettingsOpError, match='no files'):
                run('detect_path_map', {'url': 'plex', 'token': 't'}, stash_gql=self.stash_gql)

    def test_needs_stash(self):
        with pytest.raises(SettingsOpError, match='Stash connection'):
            run('detect_path_map', {'url': 'plex', 'token': 't'})


def test_unknown_operation():
    with pytest.raises(SettingsOpError, match='Unknown settings operation'):
        run('format_disk', {})


# =============================================================================
# Stash2Plex.py entry point
# =============================================================================

class TestEntryPoint:

    def _main(self, args, capsys):
        import Stash2Plex
        payload = {'args': args, 'server_connection': {'Scheme': 'http', 'Host': 'stash', 'Port': 9999}}
        with patch('sys.stdin', io.StringIO(json.dumps(payload))), \
                patch.object(Stash2Plex, 'initialize') as init, \
                patch.object(Stash2Plex, 'ProcessGuard', create=True):
            Stash2Plex.main()
        init.assert_not_called()
        return json.loads(capsys.readouterr().out)

    def test_operation_output(self, capsys):
        out = self._main({'settings_op': 'schema'}, capsys)
        assert out['output']['defaults']['sync_master'] is True

    def test_operation_error(self, capsys):
        out = self._main({'settings_op': 'libraries'}, capsys)
        assert out == {'error': 'No Plex server address'}

    def test_unexpected_failure(self, capsys):
        with patch.dict(settings_ops.OPERATIONS, {'schema': MagicMock(side_effect=RuntimeError('boom'))}):
            out = self._main({'settings_op': 'schema'}, capsys)
        assert out == {'error': 'schema failed: boom'}

    def test_stash_queries_use_the_server_connection(self, capsys):
        import Stash2Plex
        seen = {}

        def fake_run(op, args, stash_gql=None):
            seen['gql'] = stash_gql
            return {}
        with patch('plex.settings_ops.run', side_effect=fake_run):
            self._main({'settings_op': 'detect_path_map'}, capsys)
        with patch.object(Stash2Plex.DirectStashInterface, '_gql', return_value={'ok': 1}) as gql:
            assert seen['gql']('query', {'a': 1}) == {'ok': 1}
        gql.assert_called_once_with('query', {'a': 1}, timeout=60)


class TestSecurityGuards:
    def test_rejects_non_http_scheme(self):
        from plex import settings_ops
        with pytest.raises(settings_ops.SettingsOpError):
            settings_ops._check_url('file:///etc/passwd')

    def test_blocks_metadata_ip(self):
        from plex import settings_ops
        with pytest.raises(settings_ops.SettingsOpError):
            settings_ops._check_url('http://169.254.169.254/latest')

    def test_get_disables_redirects(self):
        from plex import settings_ops
        with patch('requests.get', return_value=FakeResponse(body={'MediaContainer': {}})) as get:
            settings_ops._plex_get('http://plex:32400', 't', '/', 5)
        assert get.call_args.kwargs['allow_redirects'] is False
