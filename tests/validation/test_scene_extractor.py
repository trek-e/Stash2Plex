"""Tests for performer disambiguation and multi-file path extraction."""
from types import SimpleNamespace

from validation.config import Stash2PlexConfig
from validation.scene_extractor import (
    extract_scene_metadata,
    format_performer_name,
    get_scene_file_path,
    get_scene_file_paths,
)


class TestFormatPerformerName:
    def test_plain_name(self):
        assert format_performer_name({'name': 'Mike', 'disambiguation': '2'}) == 'Mike'

    def test_with_disambiguation(self):
        assert format_performer_name({'name': 'Mike', 'disambiguation': '2'}, True) == 'Mike (2)'

    def test_empty_or_missing_disambiguation(self):
        assert format_performer_name({'name': 'Mike', 'disambiguation': ''}, True) == 'Mike'
        assert format_performer_name({'name': 'Mike', 'disambiguation': None}, True) == 'Mike'
        assert format_performer_name({'name': 'Mike'}, True) == 'Mike'

    def test_no_name(self):
        assert format_performer_name({'disambiguation': '2'}, True) is None
        assert format_performer_name(None, True) is None


class TestExtractWithDisambiguation:
    scene = {'performers': [
        {'name': 'Mike', 'disambiguation': '2'}, {'name': 'Ann'},
    ]}

    def test_off_by_default(self):
        assert extract_scene_metadata(self.scene)['performers'] == ['Mike', 'Ann']

    def test_on(self):
        data = extract_scene_metadata(self.scene, include_disambiguation=True)
        assert data['performers'] == ['Mike (2)', 'Ann']


class TestFilePaths:
    def test_all_paths_ordered_deduplicated(self):
        scene = {'files': [{'path': '/a.mp4'}, {'path': ''}, {'path': '/b.mp4'}, {'path': '/a.mp4'}, {}]}
        assert get_scene_file_paths(scene) == ['/a.mp4', '/b.mp4']
        assert get_scene_file_path(scene) == '/a.mp4'

    def test_none(self):
        assert get_scene_file_paths({}) == []
        assert get_scene_file_paths({'files': None}) == []
        assert get_scene_file_path({'files': []}) is None

    def test_first_path_skips_empty_first_file(self):
        assert get_scene_file_path({'files': [{'path': None}, {'path': '/b.mp4'}]}) == '/b.mp4'


class TestConfigSetting:
    def test_default_off(self):
        cfg = Stash2PlexConfig(plex_url='http://p:32400', plex_token='t' * 20)
        assert cfg.performer_disambiguation is False

    def test_on(self):
        cfg = Stash2PlexConfig(plex_url='http://p:32400', plex_token='t' * 20,
                               performer_disambiguation=True)
        assert cfg.performer_disambiguation is True
