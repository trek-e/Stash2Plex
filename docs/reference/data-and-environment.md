# Data and Environment

## Data directory

Stash2Plex keeps all state in one directory: `$STASH_PLUGIN_DATA` when Stash sets it, otherwise `<plugin dir>/data`. It is created on demand.

| Path | Format | Purpose |
|------|--------|---------|
| `queue/data.db` | SQLite (persist-queue `SQLiteAckQueue`) | Pending, in-progress and finished sync jobs. Finished (acked) rows are kept 7 days for dedup, then pruned by maintenance. |
| `dlq.db` | SQLite | Dead letter queue: jobs that exhausted retries, with error type and context. |
| `sync_timestamps.db` | SQLite | Last successful sync time per scene (cross-session "already synced" check). Legacy `sync_timestamps.json` is imported once and renamed `.json.imported` (or `.json.bad` if unreadable). |
| `cache/`, `match_cache/` | diskcache (`cache.db` inside) | Plex lookup cache and path-to-item match cache. Trimmed by maintenance; emptied by *Clear Match Cache* (match cache). |
| `circuit_breaker.json` | JSON | Circuit breaker state. |
| `stats.json` | JSON | Processing statistics used to size the drain timeout. |
| `outage_history.json` | JSON | Outage records for *Outage Summary Report*. |
| `recovery_state.json` | JSON | Recovery detection state. |
| `reconciliation_state.json` | JSON | Last auto-reconciliation run. |
| `maintenance_state.json` | JSON | Last database maintenance run/attempt and run count (`.lock` sibling). |
| `plex_scan_throttle.json` | JSON | Throttle state for triggered Plex scans. |
| `performer_photos.json` | JSON | Remembered performer photo lookups. |
| `collection_art.json` | JSON | Registry of studio collection art already applied. |
| `device_id.json` | JSON | Stable Plex client device ID. |
| `worker.lock` | lock file | Exclusive while one process drains the queue; maintenance and `process_queue` also take it. |
| `proc_slots/proc_slot.<N>` | lock files | `ProcessGuard` concurrency slots (N = 0 … max-1). |
| `hook_autodrain.last`, `hook_autodrain.lock` | marker / lock | Cooldown between hook-triggered drains. |
| `hook_autodrain.log` | text | Output of hook-spawned drain processes; rotated at 1 MiB by default. |

## Environment variables

| Variable | Default | Effect |
|----------|---------|--------|
| `STASH_PLUGIN_DATA` | `<plugin dir>/data` | Data directory (normally set by Stash). |
| `STASH2PLEX_MAX_CONCURRENT_PROCESSES` | `5` | Maximum concurrent plugin processes (`ProcessGuard` slots). Minimum effective value 1; invalid → 5. Excess hook processes exit immediately. |
| `STASH2PLEX_HOOK_AUTODRAIN` | `1` | Set to `0`, `false`, `no` or `off` to stop identify hooks from spawning a background `process_queue` drain. |
| `STASH2PLEX_HOOK_AUTODRAIN_COOLDOWN_SECS` | `8` | Minimum seconds between hook-spawned drains. |
| `STASH2PLEX_HOOK_AUTODRAIN_LOG` | `<data dir>/hook_autodrain.log` | Log file for spawned drains. |
| `STASH2PLEX_HOOK_AUTODRAIN_LOG_MAX_BYTES` | `1048576` | Rotation size; `<= 0` disables rotation. |
| `STASH2PLEX_BATCH_JOB_DELAY_SECS` | unset | Pause between scenes during *Process Queue*, in seconds; overrides `job_delay_ms` when set. |
| `STASH2PLEX_RECONCILE_USE_PLEX_UNMATCHED` | `1` | `0`/`false`/`no` makes *Reconcile Missing Metadata Only* skip the Plex unmatched-file shortcut. |
| `STASH2PLEX_RECONCILE_MAX_SCENES` | `0` (no cap) | Caps *Reconcile Missing Metadata Only* to the newest N scenes. |

### Standalone `process_queue.py`

Reads `PLEX_URL`, `PLEX_TOKEN` and `PLEX_LIBRARY` (default `Movies`) from the environment when no `config.json` is found beside the data directory.

## Maintenance thresholds

Defined in `sync_queue/maintenance.py`:

| Constant | Value | Meaning |
|----------|-------|---------|
| `ACKED_RETENTION_SECS` | 7 days | Finished queue rows older than this are deleted. |
| `DEFAULT_FAILED_RETENTION_DAYS` | 30 | Failed queue rows and DLQ entries (`dlq_retention_days`). |
| `DELETE_BATCH_SIZE` | 5000 | Rows deleted per batch. |
| `VACUUM_MIN_FREE_BYTES` | 10 MiB | `VACUUM` runs only if free pages are at least this **and**… |
| `VACUUM_MIN_FREE_PCT` | 25 % | …at least this share of the file (see [Explanation](../explanation/architecture.md#sqlite-growth-and-vacuum)). |
| `VACUUM_DISK_HEADROOM_BYTES` / `VACUUM_DISK_FACTOR` | 50 MiB / 1.2 | Free-disk safety margin required before vacuuming. |
| `RETRY_AFTER_SKIP_SECS` | 3600 | Minimum gap after a skipped/busy attempt. |

Rows with status 0, 1 or 2 (pending / in progress) are never deleted.
