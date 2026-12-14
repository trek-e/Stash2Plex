# Matching and Sync Lifecycle

How a scene travels from Stash to Plex in v1.7.2, and why the dedup rules look the way they do. For exact keys see [Configuration](../reference/configuration.md); for structure see [Architecture](architecture.md).

## Lifecycle

```mermaid
flowchart TD
  A[Trigger: identify hook, task, Sync button, reconcile] --> B[Dedup + quality gate]
  B -->|enqueue| C[(queue/data.db)]
  C --> D[Worker: stale check]
  D --> E[Match file in Plex]
  E -->|HIGH confidence| F[Update metadata, images, collections]
  E -->|LOW / not found| G[Skip or retry]
  F --> H[ack + sync_timestamps.db]
  G -->|retries exhausted| I[(dlq.db)]
  I -->|Retry Not-Found / Recover Outage Jobs| C
```

1. **Trigger.** An identify hook (`Scene.Update.Post` with `stash_ids`), a bulk task, the Sync buttons (`sync_scenes`), or a reconciliation gap.
2. **Enqueue.** Producers go through `QueueManager.try_enqueue`, which dedups and refuses scenes with no meaningful metadata that have never synced (the quality gate).
3. **Process.** The worker takes jobs, applies the stale checks below, matches the scene in Plex, and writes the fields enabled by the `sync_*` toggles.
4. **Finish.** Success acknowledges the job and records the sync time. Transient failures are re-enqueued with backoff; after `max_retries` the job is dead-lettered.

## Matching

Stash scene paths (`files { path }`) are located in Plex by file path. With `full_path_matching` (default), the Plex item whose full path equals the Stash file wins over same-named files elsewhere, and every library holding the file is updated. When Plex and Stash see different mount points, `plex_unmatched_path_map` translates prefixes first; all matching rules are tried. With it off, only the file name is compared.

Results carry a confidence:

- **HIGH**: a single unique match. Synced.
- **LOW**: several candidates. With `strict_matching` (default) the scene is skipped; otherwise it syncs with a warning.

Not found (`PlexNotFound`) is retried (Plex may not have scanned the file yet) unless `skip_not_found` is on. `trigger_plex_scan` can request a Plex scan for it (throttled). `preserve_plex_edits` limits writes to fields that are empty in Plex.

## Two dedup windows

Stash2Plex remembers "already done" in two places with different lifetimes.

| Store | Window | Question it answers |
|-------|--------|---------------------|
| `queue/data.db` (acked rows) | **7 days** (`get_queued_scene_ids`, `completed_window=604800`) | "Was this scene queued or finished very recently?" Prevents re-enqueueing during a running batch, which otherwise loops forever when reconciliation sees completed rows as not queued. |
| `sync_timestamps.db` | Indefinite | "Has this scene been synced since this job was enqueued?" The worker drops a first-attempt job whose `enqueued_at` is not newer than the scene's last sync time (stale job from before the last sync). |

Within one run, a `recently_synced` set also skips repeats.

### Why DLQ recovery uses `completed_window=0`

*Recover Outage Jobs* and *Retry Not-Found Entries* re-queue DLQ entries, first excluding scenes "already queued". With the default 7-day window, acked rows left by **earlier failed attempts of the same scene** would count as queued, and every DLQ entry would be falsely skipped as "already queued" although nothing is waiting. Recovery therefore calls `get_queued_scene_ids(queue_path, completed_window=0)`: only pending/in-progress rows (status 0/1/2) block it.

Recovery has more gates: Plex must pass a health check, the scene must still exist in Stash, and only specific error types are eligible. `PlexServerDown` for outages; `PlexNotFound` plus hydration failures that were auth/network/timeout (HTTP 401, 403, 408, 429 or network signatures) for *Retry Not-Found*. Permanent errors (`PlexPermanentError`, `PlexAuthError`, `PlexPermissionError`) are never retried automatically.

## Reconciliation

Reconciliation finds gaps the hook missed: scenes with empty Plex metadata, stale syncs (Stash updated after the last sync), and, for the Recent and Last 7 Days scopes, scenes missing from Plex. The `all` and `missing_metadata` scopes start from Plex's file list (Plex-first); the others from Stash's recently updated scenes. Auto-reconciliation runs on task/hook invocation when `reconcile_interval` says it is due (a check-on-invocation scheduler, since there is no daemon). Gaps are enqueued like any other job.

## Images

Poster style `fit` composites the screenshot over a blurred backdrop (`poster_backdrop_visibility`), `crop` uploads it as is. Non-JPEG/PNG images (notably WebP) are converted to JPEG before upload so Plex's UltraBlur processing can read them; see [Architecture](architecture.md#plex-image-handling).

## Maintenance interplay

Acked rows exist partly to drive the 7-day dedup, which is why maintenance keeps them 7 days before pruning and compacting with a threshold-gated `VACUUM` ([why](architecture.md#sqlite-growth-and-vacuum)).
