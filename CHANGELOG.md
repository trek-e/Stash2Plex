# Changelog

All notable changes to Stash2Plex will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.8.0] - 2026-12-31

### Added

- **`sync_director` setting**: opt-in sync of Stash `director` to Plex Movie `director` tags (comma/semicolon-separated names are split, deduplicated, and locked). Off by default.
- **Force Sync All Scenes to Plex (`mode: force_all`)**: re-queues every scene in your Plex libraries, bypassing `sync_timestamps.db` and the 7-day completed-job deduplication window so setting changes like `performer_disambiguation` or `sync_director` can be pushed across the whole library.

## [1.7.5] - 2026-12-30

### Fixed

- **Performer photos (legacy Stash URLs)**: treats legacy Stash-hosted actor thumb URLs (`/performer/<id>/image` or URLs containing `apikey=`) as unshowable even when Plex's local photo transcoder returns `200`, automatically replacing them with public stash-box URLs (or Plex uploads in `auto` mode), purging any cached legacy URLs from `performer_photos.json`, and running thumb-persistence verification/retry under `preserve_plex_edits=True`.

## [1.7.4] - 2026-12-29

### Added

- **`performer_disambiguation` setting**: appends the Stash performer disambiguation in parentheses (`Mike (2)`) so Plex keeps same-named performers separate. Off by default.

### Fixed

- **Performer photos**: verifies uploaded loopback photo URLs before caching them as showable, verifies `actor.thumb` persistence after edit (retrying once via remove-and-readd on existing actors and evicting stale cache entries on failure), and allows `auto` mode to fall back to Stash uploads when a stash-box endpoint fails permanently.
- **Merged scenes**: a scene with several files now matches Plex by any of its files in hooks, reconciliation and Plex-first lookups, not only the first.
- **Matcher logging**: LOW-confidence candidate logs list every file path of each candidate.

## [1.7.3] - 2026-12-28

### Security

- **Queue, DLQ and cache serialization**: JSON replaces pickle for the queue, DLQ and cache, removing unsafe deserialization.
- **Data directory**: created with `0700` permissions; files are written atomically via `mkstemp`.
- **HTTP hardening**: credentials are stripped on redirects; HTTP response and Pillow image size caps added; `settings_ops` redirect/SSRF handling hardened.
- **CI/CD**: GitHub Actions pinned to full commit SHAs, `persist-credentials: false` on read-only workflows, release workflow passes values via `env:` with version validation and a unique release-notes delimiter; `stashapp-tools>=0.2.59`.

## [1.7.2] - 2026-12-14

### Fixed

- **DLQ Recovery False "Already Queued" Skips**: **Retry Not-Found Entries** and **Recover Outage Jobs** no longer skip DLQ items younger than 7 days as "already queued" because of acked (completed) retry rows left in `queue/data.db` by earlier failed attempts. Only pending and in-progress queue rows now block recovery.

## [1.7.1] - 2026-12-13

### Added

- **Database Maintenance**: A **Database Maintenance** task (`db_maintenance`) and a weekly automatic run (setting `db_maintenance_interval_days`, default 7, `0` = manual only) that prune acked (older than 7 days) and failed (older than `dlq_retention_days`) queue rows, old DLQ entries and expired cache entries, remove leftover pre-v1.6.18 `cache/cache` and `cache/match_cache` folders, and `VACUUM` the queue and DLQ databases when at least 10 MB and 25% is free space and the disk has room. It skips when another Stash2Plex process is busy and never runs from hooks. Fixes `queue/data.db` and `dlq.db` growing without bound.

## [1.7.0] - 2026-12-11

### Added

- **Settings Window**: A **Settings** button beside Stash2Plex in Settings > Plugins opens a window with the settings grouped into tabs, showing real defaults. It can sign in with Plex, pick a server and an address Stash can reach, choose libraries from a list, and detect the path map by finding Plex's files in Stash. Stash's plain list of settings is folded away behind a button. While there are unsaved changes or a Plex sign-in is under way, only the window's own buttons close it. Library names containing a comma can't be ticked, since the library setting is a comma-separated list.
- **Settings Operations**: The plugin answers the window's requests (`settings_op`: `schema`, `probe`, `libraries`, `detect_path_map`) through Stash's `runPluginOperation`, without starting the queue or worker. A server check fails unless the address answers as Plex. Path map detection compares up to 50 Stash candidates per Plex file, picks the one sharing the longest path tail, counts ties that give different rules as unclear, and reports files it couldn't look up when a Stash search fails. Neither the detected rule nor a suggested one ever maps a whole drive or root (`/`) on either side.
- **Sync to Plex Buttons**: A **Sync to Plex** button in a scene's toolbar, and a **Sync N scenes to Plex** button while scenes are selected in any scene list, start a background job that queues just those scenes for Plex and processes the queue. They skip the "already synced" check and the queue's one-week "recently completed" check, so a scene can be pushed again on demand. The job then processes the whole queue, including jobs other tasks queued, so it can run longer than its own scenes need. Setting `show_sync_buttons` (default on) hides both buttons when turned off.
- **Sync a Library Now**: In the settings window, each movie library the plugin searches (including "Other Videos" libraries) has a **Sync now** button, which runs Sync All for that library alone as a background job. It waits until changes in the window are saved, since the job uses the saved settings, and is off while the plugin's Enabled setting is off. The library is sent as a one-item list, so a name with a comma is never split.
- **`sync_library` Task Mode**: Sync All for the Plex libraries named in `library` (one name, a list, or comma-separated). With `plex_library` set, only libraries in it are accepted, since the worker searches only those. Meant to be started with `runPluginTask`, e.g. from a settings window. Items of a list are taken whole, so a library whose name has a comma can be given as a one-item list.
- **`sync_scenes` Task Mode**: Queues the scenes given in `scene_ids` (a list, one ID or a comma-separated string; up to 5000 per run), fetching them from Stash 100 at a time. The buttons above use it through `runPluginTask`.
- **Busy Warning**: When the limit of concurrent Stash2Plex processes is reached, a task started by the user (a button or a Plugin Task) now logs a warning that it did not run, instead of a trace line. Hooks stay quiet.
- **Pause Between Scenes Setting**: `job_delay_ms` sets the pause after each synced scene (default 150 ms, as before). It applies to the background worker and to the Process Queue task. Before, the pause was fixed, and could be changed only for Process Queue through an environment variable that Docker installs rarely set. With 0, a large sync runs about 40% faster.
- **`full_path_matching` setting** (default on) to turn off the matching change below and match by file name only.
- **Network Collections**: `collection_network` also adds scenes to a collection named after their studio's parent studio.
- **Collection Prefixes**: `collection_site_prefix` and `collection_network_prefix` name collections like `Site: Brazzers Exxtra` and `Network: Brazzers`. Both default to empty, so existing studio collections keep their names.
- **Collection Summary and Poster**: `collection_details` fills in studio and network collections' summary from the studio's description and poster from its logo, padded to 2:3, in every library that has the collection. It never replaces a summary, poster or sort title set in Plex. `collection_text_posters` gives studios without a usable logo a poster with their name on it.
- **Collection Sort Titles**: `collection_sort_ignore_prefix` sorts prefixed collections by the studio name alone.
- **Scene Poster Style**: `poster_style` sets how screenshots become portrait posters. `fit` (default) shows the whole screenshot on a blurred backdrop; `crop` uploads it as is, as before. `poster_backdrop_visibility` sets how bright the blurred backdrop is, from 0% (black) to 100% (full brightness); the default is 25%.
- **Optional Pillow Dependency**: Task runs install Pillow when a setting needs it (hooks never do). A failed install is retried once a day. Without Pillow, screenshots are uploaded unchanged and collections keep Plex's poster.
- **Performer Photos**: Performers get a photo Plex can show. Plex refuses photo addresses on the local network, so photos pointing at Stash never appear. `performer_photos` (`auto` by default) uses the performer's photo from a linked stash-box site (StashDB, FansDB, JAVStash, ThePornDB...) when Plex can load it, and otherwise uploads the Stash photo into Plex. `stash-box` never uploads; `off` leaves photos alone. Photos Plex can already show are kept, including ones set through other libraries: when the performer list is written, each performer goes with the photo Plex already holds for them.
- **Performer Names Ignore Case**: A performer whose name differs only in capitals between Stash and Plex (which Plex treats as one performer) no longer makes the list be rewritten on every sync.

### Changed

- **Sync Timestamps in SQLite**: The time each scene was last synced is now kept in `sync_timestamps.db` instead of `sync_timestamps.json`. The JSON file was read and rewritten in full after every scene, so each save got slower as the library grew. Now a save writes one row. The old file is imported on first use and kept as `sync_timestamps.json.imported`. An unreadable one is kept as `sync_timestamps.json.bad`. A version older than this one won't see timestamps saved after the upgrade.
- **Full Path Matching** (on by default, so this changes behaviour on upgrade): filename matches are narrowed to the Plex item whose full path is the Stash file, translated through `plex_unmatched_path_map`. A same-named file in another folder no longer wins when the right file is in Plex too, a remembered match to such a file is redone, and an ambiguous filename match resolves when one candidate has the exact path. When Plex's paths are under a different top folder and no path map translates them, matching stays by file name, and the log suggests the path map rule to add.
- **Same File in Several Libraries**: when the same file is in several configured libraries, each copy is updated. Before, the scene was skipped as a low-confidence match, so scenes that never synced may now sync.
- **Reconciliation** uses the same matching: it looks in every library and prefers the exact file.
- **Plex Path Map**: `plex_unmatched_path_map` (now shown as "Plex Path Map") is also used for full path matching, where every rule whose Stash prefix fits is tried, so one Stash prefix can map to several Plex prefixes. Paths and prefixes compare ignoring case when the Plex or the Stash side is a Windows path (drive letter or network share), and exactly when both are Linux paths. A suggested path map rule never has `/` as a prefix (the parser drops such a rule): when Plex's path is Stash's with a folder in front removed, the shared top folder goes into both prefixes (`/media=>/data/media`).
- **Collection Details On by Default**: `collection_details` is on unless turned off, so existing studio collections get a summary and poster from Stash at their next sync. Only collections with no summary and Plex's tiled poster are changed. Turn the setting off to keep them as they are.
- **Scene Posters**: Scene posters now show the whole screenshot by default instead of Plex's centre crop. Set `poster_style` to `crop` for the old look.
- **Collection Matching**: Collection names are compared case-insensitively, as Plex compares them.
- **Your Collections Are Kept**: A sync takes a scene out only of collections the plugin makes: ones named with a collection prefix or after a Stash studio, or that it has dressed. Before, it took scenes out of every other collection, including ones made by hand in Plex.
- **Empty Collections**: A collection the plugin dressed is deleted once a sync leaves it empty, unless it shows a summary, poster or sort title set in Plex.
- **Preserve Plex Edits**: With `preserve_plex_edits` on, scenes still keep their collections, and those collections now get their summary and poster filled in too.
- **Whole-Library Tasks Start From Plex**: Sync All Scenes, Reconcile Library (All) and Reconcile Missing Metadata Only now list the files in the configured Plex libraries (paged), translate them with `plex_unmatched_path_map`, and look up only those scenes in Stash: Stash is paged by ID under the libraries' folders for IDs and paths, then full details are fetched for the matches 100 at a time. Before, they fetched every Stash scene in one request (with stashapi, `per_page: -1`), which on a large Stash could exhaust its memory, and queued scenes Plex doesn't have. Only movie libraries are listed, which includes Plex's "Other Videos" libraries. TV libraries are skipped with a warning, because the worker can't find a scene's episode in one: its search returns shows, which have no files. With an empty `plex_library`, every movie library is used.
- **Reconcile Library (All) Without Per-Scene Plex Lookups**: Plex's metadata for the empty-metadata check comes from the library listing. Scenes missing from Plex are no longer looked for in this scope (every scene it checks is in Plex); the Recent and Last 7 Days scopes still look for them.
- **Reconcile Missing Metadata Only Without the Plex Pre-Filter**: With `STASH2PLEX_RECONCILE_USE_PLEX_UNMATCHED=0`, it judges which scenes lack metadata from the library listing, instead of queueing every scene in Plex.
- **Path Comparison for Plex-First Tasks**: Paths are compared with either slash. When the Plex or the Stash path is a Windows path (drive letter or network share), case is ignored; two Linux paths must match exactly. A Stash on Windows is searched with backslash folder filters, path-map rules narrower than a library folder are searched too, and if the folder search finds nothing the whole of Stash is searched before giving up. Library names in `plex_library` and for `sync_library` are matched ignoring case, as the worker (plexapi) does.
- **Sync All Primes the Match Cache**: Each scene's Plex item, as found in the listing, is stored in the match cache, so the worker fetches it directly instead of searching. Each job also notes which of the listed libraries hold the file, and the worker skips the listed libraries that don't, instead of searching each of them for every scene. With nine libraries configured this roughly halves the time per scene. Libraries that weren't listed are still searched, and a file added to another library after the listing is picked up by the next sync.

### Fixed

- **False Release Date Warnings**: The after-sync check now compares the date Plex reports with the date that was sent. Before, it compared Plex's date-and-time with a plain date and warned on every scene that has a release date.
- **Tag and Performer Names Ignore Case**: Plex matches tag and performer names without regard to case and keeps the spelling it already has, so a Stash tag `Pool Party` links to an existing Plex `Pool party`. Sync now compares names the same way. It no longer rewrites an unchanged list, warns that a tag is missing when only its case differs, or removes a name that differs only in case. Names that differ only in case are sent once.
- **Background Image**: The Plex background is now the scene's screenshot. It was taken from Stash's `paths.preview`, which is the scene's preview video (MP4), not an image: where previews hadn't been generated Stash answered 403 and the log showed `Failed to fetch image from Stash: HTTP Error 403: Forbidden (url=.../scene/<id>/preview)`, and where they had, a video was uploaded as the background. Deferred hydration already used the screenshot.
- **Only Images Uploaded**: Poster and background bytes from Stash are checked before upload, and anything that isn't a JPEG, PNG, WebP, GIF, BMP, TIFF, AVIF or HEIF image (a video, an error page) is skipped with a warning, instead of being stored in Plex, which then logs `UltraBlurProcessor: Failed to decode image data`. Jobs queued before this fix, which carry the preview URL as their background, get the screenshot instead.
- **WebP Images Sent as JPEG**: Stash keeps scraped cover images as WebP, which Plex's UltraBlurProcessor can't decode (`Failed to decode image data`; the item gets no UltraBlur colours). Images that aren't JPEG or PNG are converted to JPEG before upload when Pillow is installed (HEIF needs the pillow-heif plugin as well). Without Pillow they are uploaded unchanged, with one warning per run.
- **Reconcile Missing Metadata Only Crash**: It stopped with a `NameError` (`filtered_scenes`) whenever Plex reported unmatched files.

## [1.6.11] - 2026-05-09

### Fixed

- **Repeated Identification Sync**: Fresh `stash_ids` identification hooks now enqueue deferred metadata sync jobs even when the scene completed a previous sync within the recent-completed dedup window. Pending and in-progress queue rows still block duplicates.
- **Deferred Hook Visibility**: Deferred identification enqueue skips now log the queue-manager reason at INFO level, making `already_pending` distinct from other filtered paths in Stash logs.
- **Release Workflow Runtime**: Updated release actions to Node 24-compatible majors (`actions/checkout@v6`, `softprops/action-gh-release@v3`).

## [1.6.10] - 2026-05-09

### Fixed

- **Identification Metadata Queue Drain**: Identification hooks now enqueue deferred metadata sync jobs even when the hook payload only contains `stash_ids`, and they trigger queue processing whenever queued work may exist, including already-pending jobs.
- **Queue Drain Trigger Seam**: Moved hook auto-drain process kickoff behind a dedicated queue drain trigger module with cooldown handling and focused tests.

## [1.6.9] - 2026-05-08

### Fixed

- **Identify Hook Auto-Drain**: Identify-complete hook now triggers asynchronous queue processing (fire-and-forget) after enqueue, so deferred sync jobs do not sit idle waiting for manual `process_queue`.
- **Identify Hook Visibility**: Added explicit identify-hook outcome logs for enqueued vs skipped events.

## [1.6.8] - 2026-05-07

### Fixed

- **Identify Hook Non-Blocking Path**: Identification hook no longer triggers immediate Plex scan or heavy scene fetch. It now enqueues deferred jobs only, reducing interference with active Stash identify runs.
- **Hook Worker Start Suppression**: Hook invocations no longer start queue-draining worker threads during initialization, avoiding per-hook startup overhead during identify bursts.
- **Deferred Job Hydration in Worker**: Jobs enqueued from identify hook can now be hydrated later in worker/task path (path + metadata fetched from Stash at processing time), preserving sync behavior while keeping hook execution lightweight.

## [1.6.7] - 2026-05-07

### Fixed

- **Identify-Only Hook Execution**: Hook path now returns immediately for non-identification events. Plugin work is restricted to `Scene.Update.Post` with `stash_ids`, preventing global Stash save/identify slowdown from unrelated hook traffic.
- **Reconcile Missing Metadata Auto-Drain**: Reconcile tasks now automatically run queue processing after enqueue (`detect + fix` in one task run), removing the manual second-step requirement.
- **Plex Unmatched Path Mapping**: Added configurable `plex_unmatched_path_map` setting so Plex unmatched file paths can be mapped to Stash/container paths before filtering.
- **Missing-Metadata Candidate Selection**: `reconcile_missing_metadata` now uses Plex unmatched candidates directly as source-of-truth, avoiding false negatives caused by matcher cache/confidence paths.
- **Missing-Metadata Runtime Stability**: Fixed missing module deployment and runtime variable initialization issues encountered in reconciliation flow.

## [1.5.7] - 2026-02-17

### Fixed

- **Queue Duplicate Processing Loop**: Fixed queue processing getting stuck in a loop re-syncing the same scene thousands of times. Both `Process Queue` (batch) and background worker now track already-processed scene IDs and skip duplicates, acking them from the queue without re-syncing.

## [1.5.6] - 2026-02-15

### Fixed

- **PlexNotFound No Longer Trips Circuit Breaker**: PlexNotFound errors (item not yet in Plex library) no longer count toward the circuit breaker failure threshold. Previously, a batch of newly added scenes that Plex hadn't scanned yet would trip the circuit breaker after 5 consecutive PlexNotFound errors, blocking syncs for items that already exist in Plex. PlexNotFound still retries with the same 12-attempt / 30s-base-delay window.

## [1.5.5] - 2026-02-15

### Fixed

- **Worker Lock Leaks**: Fixed lock not being released when config validation fails or worker thread fails to start, which could block queue processing.
- **MTBF Calculation**: Fixed incorrect Mean Time Between Failures calculation that measured time between outage starts instead of actual uptime between failures.
- **Outage End Not Recorded**: Circuit breaker `_close()` now records outage end in history, fixing incomplete outage metrics (MTTR, MTBF, availability).
- **MTTR Crash Protection**: Added defensive null check on outage duration before summing, preventing crash on corrupted data.
- **Reconciliation Scheduler Locking**: Added `fcntl.flock()` file locking to prevent concurrent processes from corrupting scheduler state.

### Improved

- **Standardized Logging**: Queue operations now use structured `shared.log` instead of raw `print()`.
- **Plex Module Exports**: `plex/__init__.py` exports now match actual usage patterns.
- **PlexClient Context Manager**: Added `close()` and `with` statement support for proper resource cleanup.
- **Configurable Batch Size**: Reconciliation batch size now configurable via `reconcile_batch_size` setting (default 100).
- **Plex Rating Extraction**: Reconciliation now extracts Plex `userRating` for metadata comparison.

## [1.5.4] - 2026-02-15

### Fixed

- **Reconciliation Quality Gate**: Reconciliation now applies the same metadata quality gate as hook handlers before enqueueing jobs. Previously, reconciliation would enqueue scenes with no meaningful metadata (no studio, performers, tags, details, or date), causing the worker to sync empty data and clear existing Plex values. Scenes still being identified by stash-box are now correctly deferred.

## [1.5.2] - 2026-02-15

### Fixed

- **Reconciliation Date Filter**: "Reconcile Library (Last 7 Days)" and "Reconcile Library (Last 24 Hours)" now filter by date added (`created_at`) instead of metadata update date (`updated_at`). Previously, scenes with recently edited metadata would be included even if they were added long ago, while newly added scenes with no metadata edits could be missed.

## [1.5.1] - 2026-02-15

### Fixed

- **Concurrent Worker Contention During Scans**: During bulk scans, many hook processes fired simultaneously, each starting its own worker thread competing for the same queue and Plex API. This caused cascading 30s timeouts where no job ever completed and metadata was never updated. Now uses file-based worker exclusion lock (`fcntl.flock`) — only one plugin process drains the queue at a time. Other processes enqueue their job and exit immediately (< 100ms). Lock auto-releases on process exit, even on crashes.

## [1.5.0] - 2026-02-15

### Added

- **Circuit Breaker Persistence**: Circuit breaker state (CLOSED/OPEN/HALF_OPEN) now persists to `circuit_breaker.json` and survives plugin restarts. No more reset-to-CLOSED during Plex outages. File locking prevents race conditions from concurrent invocations.
- **Health Check Task**: New "Health Check" task in Stash UI shows Plex server connectivity, response latency, and circuit breaker status. Uses deep `/identity` endpoint check that validates database access (prevents false positives during Plex startup).
- **Active Health Probes**: Worker loop performs active health checks during Plex outages with exponential backoff (5s → 10s → 20s → 60s cap), complementing passive monitoring from job results.
- **Automatic Recovery Detection**: Plugin automatically detects when Plex recovers from an outage and drains the pending queue — no manual "Process Queue" needed. Recovery runs on every plugin invocation with minimal overhead when healthy.
- **Graduated Recovery Rate Limiting**: Queue draining after recovery uses token bucket algorithm with graduated rate scaling (5 → 20 jobs/sec over 5 minutes) to avoid overwhelming a just-recovered Plex server. Error rate monitoring backs off automatically if failures spike.
- **Outage History & Metrics**: Tracks last 30 outages with start/end times, duration, and calculates MTTR, MTBF, and availability percentage. Circular buffer automatically evicts oldest records.
- **Outage Summary Report Task**: New "Outage Summary Report" task in Stash UI shows detailed outage statistics — history, metrics, and current status.
- **Enhanced Queue Status**: "View Queue Status" now displays circuit breaker state, recovery timing, and recent outage history alongside queue statistics.
- **DLQ Outage Recovery Task**: New "Recover Outage Jobs" task re-queues dead letter entries that failed during Plex outages. Three-gate validation (Plex health → deduplication → scene existence) ensures safe, idempotent recovery. Conservative default recovers PlexServerDown errors only.

### Technical Details

- Recovery state persists across plugin restarts via `recovery_state.json`
- Rate limiter state reconstructable from timestamps for cross-restart continuity
- Zero overhead during normal operation — rate limiting and recovery checks only activate during/after outages
- All new modules have 90%+ test coverage

## [1.4.3] - 2026-02-14

### Fixed

- **Reconciliation Broken on First Use**: Fixed `'PlexClient' object has no attribute 'connect'` error when running any reconciliation task. The reconciliation engine was calling `client.connect()` which doesn't exist on PlexClient — the correct API is the `.server` property which lazily initializes the connection.

## [1.4.2] - 2026-02-14

### Added

- **Configurable Missing Detection**: New `reconcile_missing` setting (default: true) to enable/disable "missing from Plex" detection during reconciliation. Disable when your Stash library is a superset of Plex to prevent noise from scenes that intentionally have no Plex match.

### Configuration

- `reconcile_missing` - Include "missing from Plex" detection in reconciliation (default: true)

## [1.4.1] - 2026-02-14

### Changed

- **Shared Logging Module**: Extracted duplicated Stash log functions from 6 files into `shared/log.py` with `create_logger()` factory.
- **Shared Scene Extractor**: Consolidated duplicated scene-to-job-data transformation from 3 files into `validation/scene_extractor.py`.
- **Refactored Gap Detection Engine**: Broke `_build_plex_data()` into focused setup methods (`_connect_to_plex()`, `_init_caches()`, `_get_library_sections()`).
- **Refactored Task Dispatch**: Replaced 157-line `handle_task()` with dispatch table and separate `handle_bulk_sync()` function.
- **Refactored Metadata Sync**: Broke 347-line `_update_metadata()` into focused field sync methods (`_build_core_edits()`, `_sync_performers()`, `_upload_image()`, `_sync_tags()`, `_sync_collection()`).

## [1.4.0] - 2026-02-14

### Added

- **Gap Detection Engine**: Detects three types of metadata gaps between Stash and Plex — empty metadata (Plex has no data but Stash does), stale syncs (Stash updated since last sync), and missing items (Stash scenes with no Plex match). Uses batch processing and deduplication for large libraries.
- **Manual Reconciliation Tasks**: Three new Stash UI tasks — "Reconcile Library (All)", "Reconcile Library (Recent)", and "Reconcile Library (Last 7 Days)" — to detect and queue metadata gaps on demand. Logs progress summary with gap counts by type.
- **Auto-Reconciliation Scheduler**: Automatic gap detection using check-on-invocation pattern (no threads/timers needed). Triggers on Stash startup (if >1 hour since last run, recent scope) and at configurable intervals.
- **Enhanced Queue Status**: "View Queue Status" now displays reconciliation history — last run time, scope, scenes checked, gaps found by type (empty/stale/missing), and enqueued count.
- **Configurable Reconciliation Settings**: `reconcile_interval` (never/hourly/daily/weekly, default: never) and `reconcile_scope` (all/24h/7days, default: 24h) settings in Stash plugin UI.

### Configuration

- `reconcile_interval` - Auto-reconciliation interval (never/hourly/daily/weekly, default: never)
- `reconcile_scope` - Default scope for auto-reconciliation (all/24h/7days, default: 24h)

## [1.3.4] - 2026-02-09

### Fixed

- **Identification Events Blocked by Scan Gate**: Fixed metadata sync never firing after stash-box identification. The entry point correctly bypassed the scan-running gate for identification events, but `on_scene_update()` had its own scan-running check without the same bypass — causing the identify job (still in Stash's job queue) to block the very metadata sync it should trigger. Now passes `is_identification` flag through to skip the redundant gate.
- **Redundant Plex Scan on Identification**: Removed duplicate `trigger_plex_scan_for_scene()` call during identification events. `Scene.Create.Post` already triggers the Plex scan when the file is first discovered; the identification path no longer triggers a second scan.

## [1.3.3] - 2026-02-08

### Fixed

- **Batch Processor Backpressure**: Added 0.15s pause between jobs in the batch processor (`Process Queue` task) to prevent overwhelming Plex with rapid API calls. Previously had no throttle, causing circuit breaker trips around item 160+ during large batch syncs.
- **Debug Logging Visibility**: Debug-gated log messages (`debug_logging=true`) now appear in Stash UI. Previously used `log_debug()` which Stash filters out, making the debug logging feature effectively broken. All 19 instances across processor and matcher promoted to `log_info()` with `[DEBUG]` prefix.
- **Silent Batch Errors**: TransientError in batch processor now logs at WARN level with error details. Previously logged at DEBUG level, making circuit breaker failures invisible.
- **Circuit Breaker Cause**: Circuit breaker OPEN message now includes the last error type and message (e.g., "Circuit breaker OPEN — Plex may be unavailable (last error: ReadTimeout: read timed out)").

### Added

- **Configurable Max Tags**: New `max_tags` setting (default: 100, range: 10-500) replaces the hardcoded limit of 50 tags per Plex item. Scenes with many tags (50-89 was common) no longer trigger excessive truncation warnings.

### Configuration

- `max_tags` - Maximum number of tags/genres to sync per Plex item (default: 100)

## [1.3.2] - 2026-02-08

### Added

- **Debug Logging Mode**: New `debug_logging` setting enables verbose step-by-step logging for troubleshooting. Logs detailed information about queue polling, circuit breaker state, matching decisions, metadata comparisons, and API calls.
- **Path Obfuscation**: New `obfuscate_paths` setting replaces file paths in logs with deterministic word substitutions for privacy when sharing logs.

### Fixed

- **Background Image Sync**: Fixed background/fanart images not syncing to Plex.
- **Poster Upload Reliability**: Improved image fetching from Stash with proper authentication headers.

### Configuration

- `debug_logging` - Enable verbose debug logging (default: false)
- `obfuscate_paths` - Obfuscate file paths in logs for privacy (default: false)

## [1.3.1] - 2026-02-07

### Fixed

- **Identification Events Blocked**: Fixed `Scene.Update.Post` events from stash-box identification being blocked by the scan-running gate. Identification events now pass through correctly even during library scans.

## [1.3.0] - 2026-02-07

### Added

- **Multi-Library Support**: New comma-separated `plex_library` format (e.g., `"Adult, Movies, TV Shows"`). Stash2Plex searches only configured libraries instead of all.

### Fixed

- **O(n²) Reprocessing**: Fixed queue items being reprocessed exponentially due to nack-without-ack cycle. Items now properly acknowledge before requeue.
- **Queue Doubling**: Fixed duplicate jobs created when items were nacked and re-enqueued simultaneously.
- **Stuck Queue Items**: Fixed items stuck in "active" state after worker restart, blocking queue processing.
- **Server-Down Handling**: Clean handling when Plex is unreachable — no DLQ entries, no traceback spam. Transient connection errors now retry gracefully.
- **Queue Empty Exception**: Fixed catching wrong `Empty` exception (`queue.Empty` vs `persistqueue.exceptions.Empty`).
- **Clear Queue Errors**: Fixed clear queue task causing worker errors and stale processing loop.

### Configuration

- `plex_library` now accepts comma-separated values for multiple libraries

## [1.2.7] - 2026-02-06

### Fixed

- **PEP 668 Externally Managed Environment**: pip fallback now passes `--break-system-packages` to handle Python 3.12+ on Alpine/Debian/Ubuntu containers that block system-wide pip installs. Also updated the actionable error message to include the flag so manual installs work on first try.

## [1.2.6] - 2026-02-05

### Fixed

- **Exponentially Inflated Stats**: Fixed `save_to_file` double-counting cumulative stats on every save. Stats were merged with existing file values even though the in-memory stats already contained the loaded totals, causing counts to grow exponentially (reaching 10^32 after enough save cycles). Now uses simple overwrite since `load_from_file` already provides the cumulative base.

## [1.2.5] - 2026-02-05

### Fixed

- **Plex Read Timeouts During Bulk Sync**: Consolidated up to 6 `plex_item.reload()` calls per job into a single deferred reload, reducing HTTP roundtrips by ~5 per scene. Added `requests.Session` for connection pooling/keep-alive and a 150ms inter-job pause to prevent overwhelming Plex with rapid-fire requests.
- **Job ID Logging**: Fixed `Job None completed` in worker logs. Jobs now get monotonically increasing IDs for log correlation.
- **Redundant Metadata Updates**: Core metadata fields (title, studio, summary, tagline, date) are now compared against current Plex values before writing. Skips the Plex API call entirely when nothing changed.

## [1.2.4] - 2026-02-05

### Improved

- **Bulk Sync Skips Already-Synced Scenes**: "Sync Recent Scenes" and "Sync All Scenes" now use sync timestamps to skip scenes that haven't changed since their last successful sync. Dramatically speeds up repeated bulk syncs by only processing scenes that actually need updating.

## [1.2.3] - 2026-02-05

### Fixed

- **Stash-box Identification Race Condition**: Prevented empty metadata from being synced to Plex when `Scene.Update.Post` fires before stash-box identification completes. A metadata quality gate now defers sync when no meaningful metadata (studio, performers, tags, details, date) is present, allowing the post-identification update to carry the real data.

## [1.2.2] - 2026-02-05

### Fixed

- **Robust Dependency Installation**: Replaced fragile dependency loading with three-step approach: PythonDepManager → pip fallback → actionable error message. Fixes `ModuleNotFoundError` when PythonDepManager fails or dependencies are installed to the wrong Python.
- **requirements.txt as Source of Truth**: Dependencies are now parsed from `requirements.txt` instead of being hardcoded in three separate places. Adding a dependency only requires updating `requirements.txt`.
- **Broader Exception Handling**: `ensure_import()` errors (network failures, permission issues) are now caught properly instead of only catching `ImportError`.
- **Actionable Error Messages**: When dependencies can't be installed, the error now shows the exact Python path Stash is using and the exact `pip install` command to run.

## [1.2.1] - 2026-02-04

### Fixed

- **Docker Dependency Installation**: Fixed dependencies not auto-installing in Docker environments. PythonDepManager requires explicit `ensure_import()` calls rather than reading `requirements.txt`. Plugin now properly calls `ensure_import()` at startup to install pydantic, plexapi, tenacity, persist-queue, diskcache, and stashapi.

## [1.2.0] - 2026-02-04

### Added

- **Queue Status Task**: View pending queue count, DLQ count, and error summary directly from Stash UI
- **Clear Queue Task**: Delete all pending queue items with confirmation dialog
- **Clear DLQ Task**: Remove all dead letter queue entries with confirmation
- **Purge DLQ Task**: Remove DLQ entries older than 7 days
- **Process Queue Task**: Manually trigger foreground queue processing that runs until empty (no timeout limits)
- **Progress Feedback**: Processing shows progress every 5 items or 10 seconds during manual queue processing
- **Smart Timeout Calculation**: Dynamic timeout based on measured average processing time per item
- **Cold Start Handling**: Conservative 2.0s/item estimate when no history available, gradually trusting measured data

### Changed

- **Timeout Guidance**: When queue processing times out, message now guides users to use "Process Queue" task to continue
- **Timeout Clamping**: Calculated timeout clamped to 30-600 second range for safety

### Configuration

- 5 new tasks available in Stash plugin menu:
  - View Queue Status
  - Clear Pending Queue
  - Clear Dead Letter Queue
  - Purge Old DLQ Entries
  - Process Queue

## [1.1.6] - 2026-02-03

### Fixed

- **Scene.Create.Post During Scans**: Fixed `trigger_plex_scan` not working because Scene.Create.Post hooks were being skipped during active Stash scans. Now allows Scene.Create.Post through to trigger Plex scan for new files.

## [1.1.5] - 2026-02-03

### Added

- **Plex Library Scan Trigger**: New `trigger_plex_scan` setting that triggers a Plex library scan when Stash identifies a new scene. This ensures Plex discovers files added via Stash before metadata sync occurs.
- **Scene.Create.Post Hook**: Plugin now listens for new scene creation events to trigger Plex scans immediately when files are discovered.

### Configuration

- `trigger_plex_scan` - Enable automatic Plex library scans when Stash identifies scenes (default: false)

## [1.1.4] - 2026-02-03

### Changed

- **Batch Scene Fetching**: Instead of making individual GraphQL calls per scene, all scene data is now fetched in a single batch query. This prevents Stash from killing the plugin due to timeout when processing large queues.

## [1.1.3] - 2026-02-03

### Added

- **Dynamic Queue Timeout**: Processing timeout now scales based on queue size (~2s per item, min 30s, max 600s)
- **Progress Logging**: Queue processing logs progress every 10 items

### Changed

- **Timeout Recovery**: Better timeout error message with recovery instructions

## [1.1.2] - 2026-02-03

### Fixed

- **Log Noise**: Sanitization messages (for cleaning invisible characters) now log at debug level instead of warning, reducing false error noise in Stash logs

## [1.1.1] - 2026-02-03

### Fixed

- **Job Validation**: Path, poster_url, and background_url fields are now correctly included in sanitized job data, fixing "missing file path" errors

## [1.1.0] - 2026-02-03

### Added

- **Metadata Sync Toggles**: Selectively enable/disable syncing for each field type (studio, summary, tagline, date, performers, tags, poster, background, collection)
- **Master Sync Toggle**: Single setting to disable all field syncing while keeping the plugin active
- **Performance Caching**: Disk-backed caching for Plex library data (1-hour TTL) and match results, reducing API calls significantly
- **Sync Statistics**: Track success/failure counts, timing metrics, and match confidence with batch summary logging every 10 jobs
- **Stats Persistence**: Statistics saved to `stats.json` for cross-session tracking
- **Partial Failure Recovery**: Per-field error handling so one field failure doesn't fail the entire sync
- **Response Validation**: Detect silent Plex API failures by validating responses
- **Field Limits**: Enforce Plex field length limits with automatic truncation
- **Emoji Sanitization**: Optional stripping of emojis from metadata (configurable)
- **Persistent Device Identity**: Stash2Plex now appears as a consistent device in Plex, eliminating "new device" notifications
- **Comprehensive Test Suite**: 500+ tests with >80% code coverage
- **Documentation**: Complete user guide, architecture documentation, and API reference (MkDocs)

### Changed

- **Missing Fields Behavior**: When a field is present in Stash data but empty/null, it now clears the existing Plex value (previously preserved)
- **Improved Logging**: Structured batch summaries with JSON output for log aggregation tools

### Fixed

- **"New Device" Spam**: Plex no longer shows new device notifications on each sync operation

## [1.0.0] - 2026-02-03

### Added

- **Persistent Queue**: SQLite-backed queue that survives Stash restarts
- **Automatic Retry**: Failed syncs retry with exponential backoff and jitter
- **Circuit Breaker**: Protects Plex from being hammered when it's unavailable
- **Dead Letter Queue**: Permanently failed jobs stored for manual review
- **Crash Recovery**: In-progress jobs automatically resume after restart
- **Confidence Scoring**: HIGH/LOW confidence matching to avoid false positives
- **Late Update Detection**: Catches metadata changes after initial sync
- **Hook Handler**: Fast (<100ms) event capture that doesn't block Stash
- **Input Validation**: Pydantic-based validation prevents bad data from reaching Plex API

### Configuration

- `plex_url` - Plex server URL (required)
- `plex_token` - Plex authentication token (required)
- `plex_library` - Plex library name (recommended)
- `enabled` - Enable/disable the plugin
- `max_retries` - Maximum retry attempts before DLQ
- `poll_interval` - Seconds between queue polls
- `strict_matching` - Skip sync when multiple matches found
- `preserve_plex_edits` - Don't overwrite existing Plex values
- `connect_timeout` - Plex connection timeout
- `read_timeout` - Plex read timeout

[1.3.3]: https://github.com/trek-e/Stash2Plex/compare/v1.3.2...v1.3.3
[1.3.2]: https://github.com/trek-e/Stash2Plex/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/trek-e/Stash2Plex/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/trek-e/Stash2Plex/compare/v1.2.7...v1.3.0
[1.2.7]: https://github.com/trek-e/Stash2Plex/compare/v1.2.6...v1.2.7
[1.2.6]: https://github.com/trek-e/Stash2Plex/compare/v1.2.5...v1.2.6
[1.2.5]: https://github.com/trek-e/Stash2Plex/compare/v1.2.4...v1.2.5
[1.2.4]: https://github.com/trek-e/Stash2Plex/compare/v1.2.3...v1.2.4
[1.2.3]: https://github.com/trek-e/Stash2Plex/compare/v1.2.2...v1.2.3
[1.2.2]: https://github.com/trek-e/Stash2Plex/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/trek-e/Stash2Plex/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/trek-e/Stash2Plex/compare/v1.1.6...v1.2.0
[1.1.6]: https://github.com/trek-e/Stash2Plex/compare/v1.1.5...v1.1.6
[1.1.5]: https://github.com/trek-e/Stash2Plex/compare/v1.1.4...v1.1.5
[1.1.4]: https://github.com/trek-e/Stash2Plex/compare/v1.1.3...v1.1.4
[1.1.3]: https://github.com/trek-e/Stash2Plex/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/trek-e/Stash2Plex/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/trek-e/Stash2Plex/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/trek-e/Stash2Plex/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/trek-e/Stash2Plex/releases/tag/v1.0.0
