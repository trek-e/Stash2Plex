# Stash2Plex

Sync metadata from Stash to Plex with queue-based reliability.

[![Tests](https://img.shields.io/badge/tests-999%2B-brightgreen)](tests/)
[![Coverage](https://img.shields.io/badge/coverage-%3E80%25-brightgreen)](pytest.ini)
[![License](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)

## Overview

Stash2Plex is a Stash plugin that automatically syncs scene metadata from Stash to Plex. When a scene is identified in Stash, or when you click **Sync to Plex** or run a sync task, Stash2Plex queues the metadata (title, studio, performers, tags) and syncs it to the matching item in your Plex library.

**Key features:**

- **Persistent queue** - Jobs survive Stash restarts; nothing is lost if Stash crashes
- **Automatic retry** - Failed syncs retry with exponential backoff
- **Circuit breaker** - Protects Plex from being hammered when it's down
- **Crash recovery** - In-progress jobs automatically resume after restart
- **Queue management** - View status, clear queue, and manage failed jobs from Stash UI
- **Process Queue** - Foreground processing that runs until the queue is empty
- **Performance caching** - Reduces Plex API calls with disk-backed caching
- **Selective sync** - Toggle which metadata fields sync to Plex
- **Dynamic timeouts** - Processing timeout scales with queue size automatically
- **Metadata reconciliation** - Detect and fix gaps: empty metadata, stale syncs, missing Plex items
- **Auto-reconciliation** - Scheduled gap detection on startup and at configurable intervals
- **Plex scan trigger** - Optionally trigger Plex library scan when Stash discovers new scenes
- **Sync statistics** - Track success rates and timing with batch summaries
- **Connection pooling** - HTTP keep-alive reduces connection overhead during bulk sync
- **Smart skip** - Bulk sync skips already-synced scenes and unchanged metadata fields
- **Automatic dependency installation** - Dependencies install via PythonDepManager or pip fallback

**Use Stash2Plex if you:**

- Organize your media metadata in Stash
- Want Plex to reflect the same titles, studios, performers, and tags
- Need reliable syncing that handles network issues gracefully

## Quick Start

**Prerequisites:**

- Stash v0.32 or later running
- Plex Media Server running and accessible from Stash
- Your Plex authentication token

### Get Your Plex Token

The easiest way: after installing, open **Settings > Plugins**, click **Settings**
beside Stash2Plex and choose **Sign in with Plex**. The settings window then
lists your servers and libraries to pick from. To find the token by hand:

1. Open Plex Web App and sign in
2. Open any item in your library
3. Click the three-dot menu and select "Get Info"
4. Click "View XML"
5. In the URL bar, find `X-Plex-Token=YOUR_TOKEN_HERE`

Alternatively, see [Plex's official guide](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).

### Installation

1. **Install PythonDepManager** (recommended):

   Settings > Plugins > Available Plugins > search "PythonDepManager" > Install

   > PythonDepManager is recommended but not strictly required. Stash2Plex can install dependencies via pip as a fallback.

2. **Download Stash2Plex** to your Stash plugins directory:

   ```bash
   cd ~/.stash/plugins
   git clone https://github.com/trek-e/Stash2Plex.git
   ```

   Or download and extract the ZIP from the [releases page](https://github.com/trek-e/Stash2Plex/releases).

3. **Reload plugins** in Stash:

   Settings > Plugins > Reload Plugins

4. **Configure required settings** in Stash:

   Settings > Plugins > Stash2Plex

   | Setting | Value |
   |---------|-------|
   | Plex URL | `http://localhost:32400` (or your Plex server address) |
   | Plex Token | Your X-Plex-Token from above |
   | Plex Library | Name of your Plex library (e.g., `Movies`) |

5. **Test the sync:**

   - Open a scene and click **Sync to Plex** in the toolbar
   - Check Plex: the title, studio and performers should match Stash

That's it! Stash2Plex is now syncing metadata from Stash to Plex.

## How It Works

1. **Hook triggers** - When a scene is **identified**, the `Scene.Update.Post` hook fires. Ordinary manual edits are not auto-synced; use **Sync to Plex** or a task
2. **Job queued** - The sync job is saved to a SQLite-backed persistent queue
3. **Worker syncs** - Background worker matches the scene to Plex and applies metadata
4. **Retry on failure** - If Plex is down, the job retries with exponential backoff
5. **Dead letter queue** - Permanently failed jobs (e.g., no Plex match) go to a DLQ for review

## Plugin Tasks

Stash2Plex provides these tasks accessible from **Settings > Plugins > Stash2Plex**:

| Task | Description |
|------|-------------|
| **Sync All Scenes** | Sync every scene whose file is in your Plex libraries (starts from Plex's list of files) |
| **Sync Recent Scenes** | Sync scenes updated in the last 24 hours |
| **View Queue Status** | Show pending queue, DLQ counts, and reconciliation history |
| **Clear Pending Queue** | Remove all pending queue items |
| **Clear Dead Letter Queue** | Remove all DLQ entries |
| **Purge Old DLQ Entries** | Remove DLQ entries older than 30 days |
| **Process Queue** | Process all pending items until empty (foreground, no timeout) |
| **Reconcile Library (All)** | Detect and queue metadata gaps for every scene whose file is in Plex |
| **Reconcile Library (Recent)** | Detect and queue metadata gaps for scenes updated in 24 hours |
| **Reconcile Library (Last 7 Days)** | Detect and queue metadata gaps for scenes updated in 7 days |
| **Reconcile Missing Metadata Only** | Queue only scenes whose Plex item is unmatched |
| **Database Maintenance** | Prune old rows and compact databases (also runs weekly, `db_maintenance_interval_days: 7`) |
| **Clear Match Cache** | Force fresh Plex lookups |
| **Retry Not-Found Entries** | Re-queue DLQ entries for scenes Plex had not scanned yet |
| **Recover Outage Jobs** | Re-queue jobs that failed during a Plex outage |
| **Health Check** / **Outage Summary Report** | Check Plex connectivity; show outage history |

The tasks that cover a whole library (Sync All Scenes, Reconcile Library
(All), Reconcile Missing Metadata Only) start from the list of files in your
Plex libraries and look up only those scenes in Stash, so their cost follows
the size of your Plex libraries, not of your Stash. If Plex and Stash see the
files under different folders, set `plex_unmatched_path_map` so the two can be
matched. Scenes in Stash that aren't in Plex at all are looked for only by
Reconcile Library (Recent) and (Last 7 Days).

### Syncing particular scenes

To push one scene now, open it and click **Sync to Plex** (the sync icon in
the toolbar, beside Organized). To push several, select them in any scene
list and click **Sync N scenes to Plex** in the bottom corner. Either starts a
background job, visible in Stash's job list, that queues those scenes even if
they were synced before and then processes the queue. To hide both buttons,
turn off `show_sync_buttons`. In the Settings window, **Sync now** beside a
library syncs just that library.

In Stash v0.32+ the **Settings > Plugins** list is collapsible, filterable and
sorted alphabetically: filter for `Stash2Plex`, expand it, then click
**Settings**. After upgrading Stash, reload plugins and hard-refresh the browser.

## Documentation

- [Tutorial: your first sync](docs/tutorials/first-sync.md)
- [Install and upgrade](docs/how-to/install-and-upgrade.md)
- [Configure path mapping](docs/how-to/configure-path-mapping.md)
- [Troubleshoot](docs/how-to/troubleshoot.md)
- [Configuration reference](docs/reference/configuration.md) - All settings explained
- [Architecture](docs/explanation/architecture.md) - System design and data flow
- [Changelog](CHANGELOG.md) - Version history

## Requirements

- **Stash** - v0.32 or later
- **Plex Media Server** - Any recent version
- **Python 3.9+** - Required by Stash
- **Python dependencies** - Installed automatically via PythonDepManager or pip:
  - `plexapi` - Plex API client
  - `pydantic` - Data validation
  - `tenacity` - Retry logic
  - `persist-queue` - SQLite-backed queue
  - `diskcache` - Performance caching
  - `stashapp-tools` - Stash API client

> **Note:** PythonDepManager is recommended for automatic dependency management. If unavailable, Stash2Plex falls back to installing dependencies via pip using Stash's Python interpreter (with `--break-system-packages` for PEP 668 compatibility on modern Linux distros). If both methods fail, the error message shows the exact pip command to run manually.

## Settings Reference

The **Settings** button beside Stash2Plex in **Settings > Plugins** opens a
window with these settings grouped into tabs, Plex sign-in, a library picker
and path map detection. See [Settings window](docs/reference/configuration.md#settings-window).

### Core Settings

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `plex_url` | string | - | Plex server URL (required) |
| `plex_token` | string | - | Plex authentication token (required) |
| `plex_library` | string | - | Plex library name (recommended) |
| `enabled` | boolean | `true` | Enable/disable the plugin |

### Behavior Settings

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `max_retries` | number | `5` | Max retry attempts before DLQ |
| `poll_interval` | number | `30` | Seconds between queue polls |
| `strict_matching` | boolean | `true` | Skip sync when multiple matches found |
| `full_path_matching` | boolean | `true` | Match by full file path (via `plex_unmatched_path_map`), and update every library holding the file |
| `plex_unmatched_path_map` | string | - | Plex/Stash path prefix translations, e.g. `/plex=>/stash; /plex2=>/stash2` |
| `preserve_plex_edits` | boolean | `false` | Don't overwrite existing Plex values |
| `connect_timeout` | number | `5` | Plex connection timeout (seconds) |
| `read_timeout` | number | `30` | Plex read timeout (seconds) |
| `trigger_plex_scan` | boolean | `false` | Trigger Plex library scan on new scenes |
| `reconcile_interval` | string | `never` | Auto-reconciliation interval (never/hourly/daily/weekly) |
| `reconcile_scope` | string | `24h` | Auto-reconciliation scope (all/24h/7days) |
| `reconcile_missing` | boolean | `true` | Include "missing from Plex" detection in reconciliation |

### Field Sync Toggles

Control which metadata fields sync from Stash to Plex. All `sync_*` settings are enabled by default.

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `sync_master` | boolean | `true` | Master toggle - when OFF, no fields sync |
| `sync_studio` | boolean | `true` | Sync studio name |
| `sync_summary` | boolean | `true` | Sync summary/details |
| `sync_tagline` | boolean | `true` | Sync tagline |
| `sync_date` | boolean | `true` | Sync release date |
| `sync_performers` | boolean | `true` | Sync performers as actors |
| `performer_photos` | string | `auto` | Performer photos Plex can show: from StashDB and other stash-box sites, else uploaded from Stash |
| `sync_tags` | boolean | `true` | Sync tags as genres |
| `sync_poster` | boolean | `true` | Sync poster image |
| `sync_background` | boolean | `true` | Sync background/fanart image (the scene's screenshot) |
| `sync_collection` | boolean | `true` | Add to collection by studio name |
| `collection_site_prefix` | string | empty | Prefix for studio collections, e.g. `Site:` |
| `collection_network` | boolean | `false` | Also add to a collection for the parent studio |
| `collection_network_prefix` | string | empty | Prefix for network collections, e.g. `Network:` |
| `collection_details` | boolean | `true` | Collection summary and logo poster from Stash |
| `collection_text_posters` | boolean | `false` | Name poster for studios without a usable logo |
| `collection_sort_ignore_prefix` | boolean | `false` | Sort prefixed collections by name alone |
| `poster_style` | string | `fit` | Scene posters: `fit` (whole screenshot) or `crop` |
| `poster_backdrop_visibility` | number | `25` | With `fit`, how much of the blurred backdrop shows, 0–100% |

See [Configuration Reference](docs/reference/configuration.md) for detailed documentation of all settings.

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and guidelines.

## License

This project is licensed under the [GNU Affero General Public License v3.0](LICENSE).
