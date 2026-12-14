# How to reconcile and recover

Run these from **Settings > Plugins** (filter for `Stash2Plex`, expand it) under the plugin's tasks. Task details: [Tasks and UI reference](../reference/tasks-and-ui.md).

## Sync specific scenes now

- One scene: open it and click **Sync to Plex** in the toolbar.
- Several: select them in a scene list and click **Sync N scenes to Plex**.
- One whole library: in the **Settings** window click **Sync now** beside the library (save first; it uses saved settings).

> The `Scene.Update.Post` hook only fires automatically when a scene is **identified**. Ordinary manual edits are not auto-synced. Use the buttons above or a task.

## Find and fix metadata gaps

| Goal | Task |
|------|------|
| Check every scene whose file is in Plex | **Reconcile Library (All)** |
| Check scenes updated in the last 24 hours | **Reconcile Library (Recent)** |
| Check the last 7 days | **Reconcile Library (Last 7 Days)** |
| Fix only Plex items that are unmatched (no metadata) | **Reconcile Missing Metadata Only** |

Then run **Process Queue** to drain the queue immediately. To run reconciliation on a schedule, set `reconcile_interval` and `reconcile_scope`.

## Recover after a Plex outage

1. Run **Health Check** and confirm Plex is reachable.
2. Run **Recover Outage Jobs** to re-queue dead-lettered jobs that failed with `PlexServerDown`.
3. Run **Process Queue**.

**Outage Summary Report** shows outage history.

## Retry scenes Plex had not scanned yet

1. Scan the library in Plex.
2. Run **Retry Not-Found Entries**. It re-queues `PlexNotFound` entries and entries dead-lettered on auth, network or timeout failures. Plex must be healthy.
3. Run **Process Queue**.

## Force fresh Plex lookups

Run **Clear Match Cache**, then **Process Queue**. Use this after moving files or changing the path map.

## Start over

- **Clear Pending Queue** discards pending jobs.
- **Clear Dead Letter Queue** discards failed jobs.
- **Purge Old DLQ Entries** removes entries older than 30 days.
