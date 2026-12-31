# Tasks and UI

## Hook

| Name | Trigger | Behaviour |
|------|---------|-----------|
| Sync Scene to Plex | `Scene.Update.Post` | Acts **only** when the update input contains `stash_ids` (a stash-box identify). Every other hook exits at once with `ok`. The hook enqueues a job without fetching the scene or scanning Plex, then starts a detached `process_queue` drain (`hook_autodrain`). See [Architecture](../explanation/architecture.md). |

## Tasks

All 17 tasks declared in `Stash2Plex.yml` (Settings → Tasks → Plugin Tasks):

| Task name | `mode` | Effect |
|-----------|--------|--------|
| Sync All Scenes to Plex | `all` | Starts from the files in your Plex libraries, queues the matching Stash scenes; scenes synced since their last change are skipped. |
| Force Sync All Scenes to Plex | `force_all` | Re-queues every scene whose file is in your Plex libraries, ignoring sync timestamps and the 7-day completed deduplication window (use after toggling `performer_disambiguation`, `sync_director`, or upgrading to replace legacy performer photos; requires `preserve_plex_edits` off to overwrite existing Plex tags/actors). |
| Sync Recent Scenes to Plex | `recent` | Queues scenes updated in the last 24 hours. |
| View Queue Status | `queue_status` | Logs queue and DLQ statistics. |
| Clear Pending Queue | `clear_queue` | Removes all pending items (completed/in-progress unaffected). |
| Clear Dead Letter Queue | `clear_dlq` | Removes every DLQ entry. |
| Purge Old DLQ Entries | `purge_dlq` (`days: 30`) | Removes DLQ entries older than 30 days. |
| Database Maintenance | `db_maintenance` | Prunes old queue/DLQ rows, trims caches, compacts databases; skips when another Stash2Plex process is busy. |
| Clear Match Cache | `clear_match_cache` | Clears cached path-to-item mappings to force fresh Plex lookups. |
| Process Queue | `process_queue` | Drains pending items until empty, with no timeout; resumes stuck queues. |
| Health Check | `health_check` | Checks Plex connectivity and circuit breaker state. |
| Outage Summary Report | `outage_summary` | Outage history, MTTR, MTBF and availability. |
| Recover Outage Jobs | `recover_outage_jobs` | Re-queues DLQ jobs that failed with `PlexServerDown` during the last outage; requires healthy Plex. |
| Retry Not-Found Entries | `retry_not_found` | Re-queues DLQ entries failed with `PlexNotFound`, plus entries dead-lettered on a recoverable auth/network/timeout failure during hydration; requires healthy Plex. |
| Reconcile Library (All) | `reconcile_all` | Gap detection for every scene whose file is in Plex (Plex-first). |
| Reconcile Library (Recent) | `reconcile_recent` | Gap detection for scenes updated in the last 24 hours. |
| Reconcile Missing Metadata Only | `reconcile_missing_metadata` | Only scenes whose Plex item is unmatched, starting from Plex's unmatched files. |
| Reconcile Library (Last 7 Days) | `reconcile_7days` | Gap detection for scenes updated in the last 7 days. |

### Internal modes (not in `Stash2Plex.yml`)

Started by the UI through `runPluginTask` / `runPluginOperation` (the Settings window's per-library "sync library" action and the Sync buttons):

| `mode` / arg | Arguments | Effect |
|--------------|-----------|--------|
| `sync_library` | `library` (name, list or comma-separated names) | Sync all scenes whose files are in the named Plex library/libraries. |
| `sync_scenes` | `scene_ids` | Sync specific scenes (used by the "Sync to Plex" buttons). |
| `settings_op` | `settings_op`: `schema`, `probe`, `libraries`, `detect_path_map` | Answers a Settings-window request immediately, without starting the queue or worker; returns `{"output": ...}` or `{"error": "..."}`. |

An unknown `mode` falls through to the bulk-sync handler. The default mode when none is given is `recent`.

After `process_queue` and the four `reconcile_*` tasks, a scheduled database maintenance may run (see `db_maintenance_interval_days`).

## Settings window

A **Settings** button appears beside Stash2Plex in Settings → Plugins (`ui/stash2plex-settings.js`, CSS `ui/stash2plex-settings.css`). It allows `connect-src https://plex.tv` for Plex sign-in. Tabs:

| Tab | Settings |
|-----|----------|
| Plex | `plex_url`, `plex_token`, `plex_library`, `plex_unmatched_path_map` |
| What to sync | `sync_master`, `sync_studio`, `sync_summary`, `sync_tagline`, `sync_date`, `sync_performers`, `performer_photos`, `performer_disambiguation`, `sync_tags`, `max_tags`, `sync_director`, `sync_poster`, `poster_style`, `poster_backdrop_visibility`, `sync_background`, `preserve_plex_edits` |
| Collections | `sync_collection`, `collection_site_prefix`, `collection_network`, `collection_network_prefix`, `collection_details`, `collection_text_posters`, `collection_sort_ignore_prefix` |
| Matching | `strict_matching`, `full_path_matching`, `skip_not_found`, `trigger_plex_scan` |
| Reconcile | `reconcile_interval`, `reconcile_scope`, `reconcile_missing` |
| Advanced | `enabled`, `stash_url`, `stash_api_key`, `max_retries`, `poll_interval`, `connect_timeout`, `read_timeout`, `job_delay_ms`, `db_maintenance_interval_days`, `show_sync_buttons`, `debug_logging`, `obfuscate_paths` |

Settings not assigned to a tab appear under Advanced. See [Configuration](configuration.md) for defaults.

## Sync buttons

`ui/stash2plex-scene-sync.js` adds a **Sync to Plex** button on scene pages and a **Sync N scenes to Plex** button for selected scenes in lists. Hide them with `show_sync_buttons` = off.
