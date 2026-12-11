"""Tests for GapDetectionEngine orchestration and integration."""

import tempfile
from datetime import datetime
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

from reconciliation.engine import GapDetectionEngine


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def mock_stash():
    """Mock StashInterface with find_scenes method."""
    stash = MagicMock()
    stash.find_scenes.return_value = []
    return stash


@pytest.fixture
def tmp_data_dir():
    """Temporary data directory for sync_timestamps and queue."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
def mock_queue():
    """Mock SQLiteAckQueue."""
    queue = MagicMock()
    return queue


@pytest.fixture
def sample_scenes():
    """Sample Stash scenes with full metadata."""
    return [
        {
            'id': '1',
            'title': 'Scene 1',
            'details': 'Scene 1 details',
            'date': '2026-02-01',
            'rating100': 80,
            'updated_at': '2026-02-10T12:00:00Z',
            'files': [{'path': '/media/scene1.mp4'}],
            'studio': {'name': 'Studio A'},
            'performers': [{'name': 'Performer 1'}],
            'tags': [{'name': 'Tag A'}],
            'paths': {'screenshot': 'http://stash/scene1.jpg', 'preview': 'http://stash/scene1_preview.mp4'}
        },
        {
            'id': '2',
            'title': 'Scene 2',
            'details': 'Scene 2 details',
            'date': '2026-02-05',
            'rating100': 90,
            'updated_at': '2026-02-12T14:00:00Z',
            'files': [{'path': '/media/scene2.mp4'}],
            'studio': {'name': 'Studio B'},
            'performers': [{'name': 'Performer 2'}],
            'tags': [{'name': 'Tag B'}],
            'paths': {'screenshot': 'http://stash/scene2.jpg'}
        }
    ]


@pytest.fixture
def mock_plex_client():
    """Mock PlexClient that returns a mock PlexServer."""
    plex_server = MagicMock()
    plex_server.friendlyName = "Test Plex Server"

    # Mock library section
    library_section = MagicMock()
    library_section.title = "Movies"
    plex_server.library.section.return_value = library_section

    client = MagicMock()
    client.connect.return_value = plex_server

    return client


# =============================================================================
# Test Cases
# =============================================================================

def test_run_detects_empty_metadata_gaps(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client):
    """Test that engine detects scenes with empty metadata in Plex."""
    # Setup: Stash scene with metadata, Plex item with no metadata
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Mock Plex to return item with no metadata
    mock_plex_item = MagicMock()
    mock_plex_item.studio = None
    mock_plex_item.actors = []
    mock_plex_item.genres = []
    mock_plex_item.summary = None
    mock_plex_item.year = None
    mock_plex_item.originallyAvailableAt = None

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.matcher import MatchConfidence
        mock_matcher.return_value = (MatchConfidence.HIGH, mock_plex_item, [mock_plex_item])

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        assert result.empty_metadata_count == 1
        assert result.scenes_checked == 1


def test_run_detects_stale_sync_gaps(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_queue_manager):
    """Test that engine detects scenes with stale sync timestamps."""
    # Setup: Scene updated at 2026-02-10, but last synced at 2026-02-01
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Create sync_timestamps.json with old timestamp
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 1, old_timestamp)

    with patch('plex.client.PlexClient') as MockPlexClient, \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'):

        # Mock Plex connection (not needed for stale detection, but engine connects anyway)
        mock_plex_server = MagicMock()
        mock_plex_server.friendlyName = "Test"
        mock_plex_server.library.section.return_value = MagicMock()
        MockPlexClient.return_value.connect.return_value = mock_plex_server

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        assert result.stale_sync_count == 1
        assert result.scenes_checked == 1


def test_run_detects_missing_gaps(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client, mock_queue_manager):
    """Test that engine detects scenes with no Plex match."""
    # Setup: Scene with no sync timestamp, matcher raises PlexNotFound
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.exceptions import PlexNotFound
        mock_matcher.side_effect = PlexNotFound("Not found")

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        assert result.missing_count == 1
        assert result.scenes_checked == 1


def test_run_enqueues_gaps_when_queue_provided(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_queue, mock_plex_client, mock_queue_manager):
    """Test that engine enqueues gaps when queue is provided."""
    # Setup: Multiple gap types
    mock_stash.find_scenes.return_value = sample_scenes[:2]

    # Scene 1: stale sync (updated after last sync)
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 1, old_timestamp)

    # Scene 2: missing (no sync, no match)
    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.exceptions import PlexNotFound
        # Scene 1 has sync timestamp, won't call matcher
        # Scene 2 has no sync timestamp, will call matcher -> PlexNotFound
        mock_matcher.side_effect = PlexNotFound("Not found")

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=mock_queue_manager)
        result = engine.run(scope="recent")

        # Should detect 1 stale + 1 missing = 2 gaps
        assert result.stale_sync_count == 1
        assert result.missing_count == 1
        assert result.total_gaps == 2

        # Should enqueue both
        assert result.enqueued_count == 2
        assert mock_queue_manager.try_enqueue.call_count == 2


def test_run_deduplicates_against_existing_queue(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_queue, mock_plex_client, mock_queue_manager):
    """Test that engine skips scenes already in queue."""
    # Setup: Scene with gap, but already in queue
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Create stale sync gap
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 1, old_timestamp)

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'):

        from sync_queue.operations import EnqueueResult

        mock_queue_manager.try_enqueue.return_value = EnqueueResult(
            enqueued=False, job=None, reason="already_pending"
        )

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=mock_queue_manager)
        result = engine.run(scope="recent")

        # Should detect gap but not enqueue
        assert result.stale_sync_count == 1
        assert result.enqueued_count == 0
        assert result.skipped_already_queued == 1
        mock_queue_manager.try_enqueue.assert_called_once()


def test_run_requeues_empty_gap_when_previous_row_completed(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client, real_queue_manager):
    """Empty metadata gaps should not be blocked by completed queue history."""
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    first = real_queue_manager.try_enqueue(1, "metadata", {"path": "/media/scene1.mp4", "studio": "old"})
    assert first.enqueued is True
    item = real_queue_manager.get_pending()
    real_queue_manager.ack(item)

    mock_plex_item = MagicMock()
    mock_plex_item.studio = None
    mock_plex_item.actors = []
    mock_plex_item.genres = []
    mock_plex_item.summary = None
    mock_plex_item.year = None
    mock_plex_item.originallyAvailableAt = None

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.matcher import MatchConfidence
        mock_matcher.return_value = (MatchConfidence.HIGH, mock_plex_item, [mock_plex_item])

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=real_queue_manager)
        result = engine.run(scope="recent")

        assert result.empty_metadata_count == 1
        assert result.enqueued_count == 1
        assert result.skipped_already_queued == 0


def test_run_deduplicates_across_gap_types(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_queue, mock_plex_client, real_queue_manager):
    """Test that engine enqueues each scene only once when it appears in multiple gap lists."""
    # Setup: Scene appears as both empty_metadata AND stale_sync gap
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Create stale sync gap (old timestamp)
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 1, old_timestamp)

    # Mock Plex item with no metadata (empty_metadata gap)
    mock_plex_item = MagicMock()
    mock_plex_item.studio = None
    mock_plex_item.actors = []
    mock_plex_item.genres = []
    mock_plex_item.summary = None
    mock_plex_item.year = None
    mock_plex_item.originallyAvailableAt = None

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.matcher import MatchConfidence
        # Scene has sync timestamp, but we'll force matcher to run by returning HIGH confidence
        # This creates both gaps: stale (sync timestamp old) + empty (Plex has no metadata)
        mock_matcher.return_value = (MatchConfidence.HIGH, mock_plex_item, [mock_plex_item])

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=real_queue_manager)
        result = engine.run(scope="recent")

        # Scene appears in both stale_sync and empty_metadata gap lists, but
        # QueueManager._pending_scene_ids deduplicates within the run — only enqueued once
        assert result.enqueued_count == 1


def test_run_scope_recent(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client):
    """Test that scope='recent' filters to last 24 hours."""
    mock_stash.find_scenes.return_value = []

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'):

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Verify find_scenes called with created_at filter (date added, not metadata update)
        assert mock_stash.find_scenes.called
        call_kwargs = mock_stash.find_scenes.call_args[1]
        assert 'f' in call_kwargs
        assert 'created_at' in call_kwargs['f']


def test_run_scope_all_starts_from_plex(mock_stash, mock_config, tmp_data_dir, sample_scenes):
    """scope='all' starts from Plex's files, not from every scene in Stash,
    and takes Plex's metadata from the listing instead of the matcher."""
    from plex.inventory import PlexFile
    from reconciliation.plex_first import PlexFirstResult

    # Scene 1: its Plex item has no metadata (empty gap). Scene 2: has some.
    listing = PlexFirstResult(
        scenes=sample_scenes[:2],
        plex_files={
            '/media/scene1.mp4': [PlexFile('Movies', '/library/metadata/1', '/media/scene1.mp4', {})],
            '/media/scene2.mp4': [PlexFile('Movies', '/library/metadata/2', '/media/scene2.mp4', {'studio': 'Studio B'})],
        },
        plex_file_count=2, not_in_stash=0, libraries=['Movies'],
    )
    with patch('reconciliation.plex_first.collect', return_value=listing) as collect, \
         patch('plex.matcher.find_plex_items_with_confidence') as matcher:
        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="all")

    collect.assert_called_once()
    assert collect.call_args.kwargs['unmatched_only'] is False
    mock_stash.find_scenes.assert_not_called()
    matcher.assert_not_called()
    assert result.scenes_checked == 2
    assert result.empty_metadata_count == 1
    assert result.missing_count == 0


def test_run_scope_all_reports_plex_errors(mock_stash, mock_config, tmp_data_dir):
    """A failure listing Plex or searching Stash is recorded, not raised."""
    with patch('reconciliation.plex_first.collect', side_effect=RuntimeError('Plex down')):
        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="all")
    assert result.scenes_checked == 0
    assert any('Plex down' in e for e in result.errors)


def test_run_handles_plex_server_down(mock_stash, mock_config, tmp_data_dir, sample_scenes):
    """Test that engine handles PlexServerDown gracefully."""
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    with patch('plex.client.PlexClient') as MockPlexClient:
        from plex.exceptions import PlexServerDown
        # Mock the .server property to raise PlexServerDown
        mock_client = MockPlexClient.return_value
        type(mock_client).server = PropertyMock(side_effect=PlexServerDown("Server down"))

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Should return partial result with error, no crash
        assert result.scenes_checked == 1
        assert len(result.errors) > 0
        assert "Plex" in result.errors[0]


def test_run_detection_only_without_queue(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client):
    """Test detection-only mode when queue=None."""
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Create stale sync gap
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 1, old_timestamp)

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('sync_queue.operations.enqueue') as mock_enqueue:

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Should detect gap but not enqueue
        assert result.stale_sync_count == 1
        assert result.enqueued_count == 0
        mock_enqueue.assert_not_called()


def test_lighter_pre_check_uses_sync_timestamps_first(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client):
    """Test that lighter pre-check marks synced scenes as matched and skips matcher when up-to-date."""
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    # Scene has sync timestamp newer than updated_at
    from sync_queue.operations import save_sync_timestamp
    recent_timestamp = datetime.now().timestamp()
    save_sync_timestamp(tmp_data_dir, 1, recent_timestamp)

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Matcher is NOT called for up-to-date synced scenes (H3)
        mock_matcher.assert_not_called()
        assert result.total_gaps == 0


def test_job_data_builder_extracts_all_fields(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_queue_manager):
    """Test _build_job_data extracts all fields correctly."""
    engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)

    job_data = engine._build_job_data(sample_scenes[0])

    assert job_data is not None
    assert job_data['path'] == '/media/scene1.mp4'
    assert job_data['title'] == 'Scene 1'
    assert job_data['details'] == 'Scene 1 details'
    assert job_data['date'] == '2026-02-01'
    assert job_data['rating100'] == 80
    assert job_data['studio'] == 'Studio A'
    assert job_data['performers'] == ['Performer 1']
    assert job_data['tags'] == ['Tag A']
    assert job_data['poster_url'] == 'http://stash/scene1.jpg'
    # The background is the screenshot too: paths.preview is a video, not an image.
    assert job_data['background_url'] == 'http://stash/scene1.jpg'


def test_scenes_without_files_skipped(mock_stash, mock_config, tmp_data_dir, mock_plex_client, mock_queue_manager):
    """Test that scenes without files are skipped gracefully."""
    scene_no_files = {
        'id': '999',
        'title': 'No Files Scene',
        'files': [],  # No files
        'updated_at': '2026-02-10T12:00:00Z'
    }

    mock_stash.find_scenes.return_value = [scene_no_files]

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'):

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Should complete without errors
        assert result.scenes_checked == 1
        assert result.total_gaps == 0
        assert len(result.errors) == 0


def test_enqueue_includes_previously_synced_scene_without_meaningful_metadata(mock_stash, mock_config, tmp_data_dir, mock_queue, mock_plex_client, mock_queue_manager):
    """A scene that has synced before is past the stash-box identify race, so a
    stale-sync gap reducing it to no metadata (e.g. its last tag/studio/
    performer was deliberately removed) must still be enqueued — see issue #9.

    Previously this test asserted the opposite (enqueued_count == 0): the
    quality gate was applied unconditionally, which is exactly the bug fixed
    by GapDetectionEngine._enqueue_gaps checking sync_timestamps membership
    before applying has_meaningful_metadata(). See
    test_enqueue_skips_never_synced_scene_without_meaningful_metadata below
    for the still-protected never-synced case.
    """
    # Scene with only title/path but no studio, performers, tags, details, or date
    bare_scene = {
        'id': '777',
        'title': 'Bare Scene No Metadata',
        'details': None,
        'date': None,
        'rating100': None,
        'updated_at': '2026-02-10T12:00:00Z',
        'files': [{'path': '/media/bare_scene.mp4'}],
        'studio': None,
        'performers': [],
        'tags': [],
        'paths': {}
    }

    mock_stash.find_scenes.return_value = [bare_scene]

    # Scene has synced before (sync_timestamp exists) — past the identify race.
    from sync_queue.operations import save_sync_timestamp
    old_timestamp = datetime.fromisoformat('2026-02-01T00:00:00+00:00').timestamp()
    save_sync_timestamp(tmp_data_dir, 777, old_timestamp)

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('sync_queue.operations.get_queued_scene_ids', return_value=set()):

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=mock_queue_manager)
        result = engine.run(scope="recent")

        # Gap is detected AND enqueued — the scene's prior sync history proves
        # it is past the identify race, so the metadata removal is deliberate.
        assert result.stale_sync_count == 1
        assert result.enqueued_count == 1
        mock_queue_manager.try_enqueue.assert_called_once()


def test_enqueue_skips_never_synced_scene_without_meaningful_metadata(mock_stash, mock_config, tmp_data_dir, mock_queue, mock_plex_client, mock_queue_manager):
    """Identify-race protection: a scene with NO prior sync history and no
    meaningful metadata must still be skipped — it may still be
    mid-identification. This is the behaviour the quality gate exists to
    protect and must not regress."""
    bare_scene = {
        'id': '778',
        'title': 'Bare Scene No Metadata',
        'details': None,
        'date': None,
        'rating100': None,
        'updated_at': '2026-02-10T12:00:00Z',
        'files': [{'path': '/media/bare_scene_778.mp4'}],
        'studio': None,
        'performers': [],
        'tags': [],
        'paths': {}
    }

    mock_stash.find_scenes.return_value = [bare_scene]
    # No sync_timestamp saved for this scene — it has never synced.

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher, \
         patch('sync_queue.operations.get_queued_scene_ids', return_value=set()):

        from plex.exceptions import PlexNotFound
        mock_matcher.side_effect = PlexNotFound("Not found")

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=mock_queue_manager)
        result = engine.run(scope="recent")

        # Gap is detected (missing — never synced, no Plex match) but NOT
        # enqueued: quality gate still blocks never-synced scenes.
        assert result.missing_count == 1
        assert result.enqueued_count == 0
        mock_queue_manager.try_enqueue.assert_not_called()


def test_reconcile_missing_disabled_skips_missing_detection(mock_stash, mock_config, tmp_data_dir, sample_scenes, mock_plex_client):
    """Test that reconcile_missing=False skips 'missing from Plex' detection."""
    mock_config.reconcile_missing = False
    mock_stash.find_scenes.return_value = [sample_scenes[0]]

    with patch('plex.client.PlexClient', return_value=mock_plex_client), \
         patch('plex.cache.PlexCache'), \
         patch('plex.cache.MatchCache'), \
         patch('plex.matcher.find_plex_items_with_confidence') as mock_matcher:

        from plex.exceptions import PlexNotFound
        mock_matcher.side_effect = PlexNotFound("Not found")

        engine = GapDetectionEngine(mock_stash, mock_config, tmp_data_dir, queue_manager=None)
        result = engine.run(scope="recent")

        # Should NOT detect missing gaps even though matcher raises PlexNotFound
        assert result.missing_count == 0
        assert result.scenes_checked == 1
