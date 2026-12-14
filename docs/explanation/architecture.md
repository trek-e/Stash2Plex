# Architecture

Stash2Plex v1.7.2 is a Stash plugin that copies scene metadata from Stash to Plex through a durable queue. This page explains how the pieces fit and why.

!!! note "Versions"
    This documentation describes the **v1.x** line (Stash v0.32+, `files { path }` scene paths, Python plugin run through `PythonDepManager`). v1.x is a *per-event* plugin: Stash starts a fresh process for every hook or task. A future v2.x line would be free to change this model; behaviour described here applies to v1.7.2.

## Process model

Stash does not keep the plugin running. It launches `Stash2Plex.py` (`interface: raw`, JSON on stdin) for each of:

- the `Scene.Update.Post` hook,
- each task (17 declared in `Stash2Plex.yml`, plus internal `sync_library`, `sync_scenes`),
- each Settings window request (`settings_op`).

```mermaid
flowchart LR
  Stash -->|hook / task / settings_op| Entry[Stash2Plex.py]
  Entry --> Guard[ProcessGuard slot]
  Guard --> Mode{kind}
  Mode -->|identify hook| Enq[enqueue job]
  Enq --> Drain[detached process_queue]
  Mode -->|task| Worker[worker drain]
  Drain --> Worker
  Worker --> Plex
  Worker --> Q[(queue/data.db)]
  Worker --> DLQ[(dlq.db)]
  Worker --> TS[(sync_timestamps.db)]
```

## Layers

| Package | Role |
|---------|------|
| `Stash2Plex.py` | Entry point: dispatches hooks, tasks, settings operations. |
| `hooks/` | Cheap hook handling and scan detection. |
| `sync_queue/` | SQLite queue, DLQ, dedup, `ProcessGuard`, drain trigger, maintenance, DLQ recovery. |
| `worker/` | Job processor, retry backoff, circuit breaker, outage history, scan throttle, studio collections. |
| `plex/` | Plex client, matcher, caches, health, performer photos, collection art, settings-window operations. |
| `validation/` | Config model, metadata models, sanitizers, quality gate, path obfuscation. |
| `reconciliation/` | Gap detection, Plex-first discovery, scheduler. |
| `shared/` | Logging and cross-platform file locking. |
| `ui/` | Settings window and Sync buttons (React-based plugin JS/CSS). |

## The identify-only hook

The hook is registered for `Scene.Update.Post`, but only acts when the update input contains `stash_ids`, which means a stash-box **identify** just completed. Reasons:

- Stash blocks the save until the hook process exits, so hooks must be near-zero overhead. Every other update exits immediately with `ok`, before any initialisation or network work.
- An identify finishing is the signal that metadata is complete enough to sync. Ordinary edits are picked up by the *Sync Recent*/*Reconcile* tasks or the Sync buttons.
- The hook does not start the worker, fetch the scene, or scan Plex; it enqueues (deferred) and returns.

### `hook_autodrain`

Because hook processes are short-lived, a queued job needs someone to process it. After enqueueing, the hook runs `QueueDrainTrigger`, which launches a **detached `process_queue` subprocess** (fire and forget). A cooldown (`STASH2PLEX_HOOK_AUTODRAIN_COOLDOWN_SECS`, default 8 s, tracked in `hook_autodrain.last` under a lock) collapses bursts into one drain, and the trigger is skipped when all process slots are already taken. Jobs persist regardless, so a skipped trigger loses nothing: any later `process_queue` run handles them. Disable with `STASH2PLEX_HOOK_AUTODRAIN=0`. Output goes to `hook_autodrain.log`.

Only one process drains at a time: the drain takes `worker.lock`; concurrent drainers exit cleanly ("already being drained").

## ProcessGuard slots

A bulk import can fire hundreds of hooks, each launching a Python interpreter. `ProcessGuard` bounds this with a directory of lock files, `proc_slots/proc_slot.<N>`, N from 0 to `STASH2PLEX_MAX_CONCURRENT_PROCESSES - 1` (default 5). A process takes an exclusive non-blocking lock on one slot before expensive init; if none is free it exits at once. The OS drops the lock when the process ends, even on crash or `SIGKILL`, so there is nothing to clean up. Maintenance also consults the guard so it never vacuums while other plugin processes are alive.

## Durability and failure handling

- **Queue**: jobs live in `queue/data.db`; they are acknowledged on success, retried with exponential backoff and jitter on transient failures (up to `max_retries`), and moved to `dlq.db` when exhausted.
- **Circuit breaker**: repeated Plex failures open the breaker (`circuit_breaker.json`) so the worker stops hammering a down server; `Health Check` shows its state.
- **Outage history** feeds *Outage Summary Report* and *Recover Outage Jobs*.
- **Crash recovery**: orphaned in-progress rows are resumed by the next task run (hooks never do this, to stay fast).

## SQLite growth and VACUUM

SQLite files never shrink by themselves: deleting rows only adds pages to a freelist. Finished queue rows (kept 7 days for dedup) and DLQ entries churn heavily during large syncs, so `queue/data.db` and `dlq.db` can bloat. The *Database Maintenance* task (and automatic runs every `db_maintenance_interval_days`, default 7, after a queue drain) therefore:

1. takes `worker.lock` non-blocking and skips if a drain is running or other plugin processes are alive;
2. prunes finished queue rows (>7 days), failed rows and DLQ entries (>30 days), never touching pending/in-progress rows;
3. trims the diskcache stores and removes orphan pre-v1.6.18 cache directories;
4. checkpoints the WAL and runs `VACUUM` **only when** the freelist is at least 10 MiB **and** at least 25 % of the file, and free disk space exceeds 1.2× the DB size plus 50 MiB.

Gating avoids rewriting a whole database (slow, needs temporary disk) for a trivial gain. Skipped or busy attempts retry after at least an hour.

## Plex image handling

Posters and backgrounds are fetched from Stash and uploaded to Plex. Stash keeps scraped covers as **WebP**, which Plex's `UltraBlurProcessor` cannot decode (`Failed to decode image data`, no UltraBlur colours). Before upload, any image that is not JPEG or PNG is converted to **JPEG** when Pillow is installed (HEIF also needs `pillow-heif`); otherwise it is uploaded unchanged with one warning. Non-image payloads (a video, an error page) are skipped.

## Stash v0.32+ compatibility

Stash exposes a scene's paths through its `files` list, so the plugin queries `files { path }` rather than a single legacy path field and considers every file of a scene. The documented target for v1.7.2 is Stash v0.32 or newer.

## Design decisions

- **SQLite queue**: survives crashes and restarts without a service.
- **File locks, not daemons**: the per-event process model needs lock-based coordination that the OS cleans up.
- **Plex-first bulk operations**: *Sync All* and *Reconcile (All)* start from the files Plex has and fetch only those scenes from Stash, avoiding giant Stash queries and syncing files Plex cannot match.
- **Confidence-based matching**: see [Matching and Sync Lifecycle](matching-and-sync-lifecycle.md).

See the [API reference](../reference/api/index.md) for module details and [Data and Environment](../reference/data-and-environment.md) for files and variables.
