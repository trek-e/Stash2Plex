# How to troubleshoot Stash2Plex

Find your symptom below. Settings are described in the [Configuration reference](../reference/configuration.md); how syncing works is in [Matching and sync lifecycle](../explanation/matching-and-sync-lifecycle.md).

## Read the logs

Open **Settings > Logs** in Stash and filter by `[Stash2Plex]`. To get more detail, enable `debug_logging` (and `obfuscate_paths` if you will share the log), reproduce the problem, then disable `debug_logging`. Debug messages appear at INFO level.

## Sync doesn't start when I edit a scene

The `Scene.Update.Post` hook only queues a sync when a scene is **identified** (organized or metadata changed during identify or scrape). Ordinary manual edits are not auto-synced. Click **Sync to Plex** on the scene, select scenes and click **Sync N scenes to Plex**, or run a sync task. Also check that `enabled` is on.

## Settings or Sync buttons missing after a Stash upgrade

Stash v0.32 uses React 18. Click **Reload Plugins** in **Settings > Plugins**, then hard-refresh the browser. Filter the plugin list for `Stash2Plex`: the list is collapsible and sorted alphabetically. Check that `show_sync_buttons` is on.

## Stash2Plex can't reach Stash (403)

Stash v0.32 returns 403 instead of the old security tripwire (#7085). Allow the plugin's host via `public_whitelist` or `trusted_proxies` in Stash's configuration, or set the Stash URL override in the plugin settings.

## Missing dependencies (ModuleNotFoundError)

Symptom: `ModuleNotFoundError: No module named 'pydantic'`.

1. Install **PythonDepManager** (Settings > Plugins > Available Plugins) and reload plugins.
2. Otherwise run the exact pip command from the error message. It uses Stash's Python, which your terminal's `pip` may not.
3. Docker: run it inside the container (`docker exec -it stash /bin/sh`).
4. "Externally managed environment" (PEP 668): add `--break-system-packages`. v1.2.7 and later do this automatically.

## Plex token invalid or expired

Symptom: `Authentication failed: Unauthorized`.

1. Open the **Settings** window and click **Sign in with Plex** again (or paste a fresh `plex_token`).
2. Click **Check connection**, **Save**, then reload plugins.

## No Plex match found

Symptom: `PlexNotFound: No Plex item found for filename`.

1. Scan the library in Plex. Retries cover about 2 hours; afterwards run **Retry Not-Found Entries**.
2. Check paths. If Plex and Stash see different folders, [configure path mapping](configure-path-mapping.md).
3. Set `plex_library` to the right library.
4. Files whose names start with `Extra`, `Bonus` or `Sample` are skipped by Plex's scanner. Rename them.
5. If Plex is a deliberate subset of Stash, enable the skip-not-found option so these scenes are not retried.

## Multiple Plex matches (strict mode)

Symptom: `LOW confidence match ... skipped (strict_matching=true)`. Rename files to be unique, enable `full_path_matching` with a correct path map, or set `strict_matching` to false (risk: wrong item updated).

## Merged scenes and performer photos

A Stash scene merged from several files matches when any one of its files is in Plex; the log lists every file path of each candidate Plex item when a match is ambiguous. If two performers share a name and Plex shows one actor (and one photo) for both, turn on `performer_disambiguation` so they sync as `Name (disambiguation)`.

## Timeouts

- **Queue timeout, or processing stops mid-queue:** run **Process Queue**, which has no time limit, or use **Sync Recent Scenes to Plex** for smaller batches.
- **Plex read timeout during bulk sync:** raise `read_timeout` (60 or more), raise `job_delay_ms`, and check Plex load.

## Circuit breaker opened

Symptom: `Circuit breaker OPEN`. After 5 consecutive Plex failures Stash2Plex pauses and retries after 60 seconds. Run **Health Check**; check Plex is up (`ReadTimeout` means overloaded, `ConnectionRefused` means down). Afterwards run **Recover Outage Jobs**.

## Dead letter queue has failed jobs

1. Run **View Queue Status** and read the errors in the logs.
2. Fix the cause (token, path, missing file).
3. Re-queue: **Retry Not-Found Entries**, **Recover Outage Jobs**, or **Sync to Plex** on the scenes.

## Scene has no file path

`No file path for scene X`: the scene has no media file. Link a file in Stash. Plex matching needs a path.

## Slow hook warning

`Hook handler exceeded 100ms target` is harmless. Sync still works.

## Docker path mapping issues

Stash2Plex matches by file path. Either mount media at the same path in both containers or add a path map.

```yaml
services:
  stash:
    volumes: ["/mnt/media:/media"]
  plex:
    volumes: ["/mnt/media:/media"]
```

Compare the file path shown in Stash and in Plex. See [Configure path mapping](configure-path-mapping.md).

## Queue management

Run these from the plugin's tasks:

| Task | Use when |
|------|----------|
| **View Queue Status** | Check pending and DLQ counts |
| **Process Queue** | Queue is stuck; runs until empty |
| **Clear Pending Queue** | Discard pending jobs |
| **Clear Dead Letter Queue** | Discard failed jobs |
| **Purge Old DLQ Entries** | Remove entries older than 30 days |
| **Database Maintenance** | Compact databases; see [Maintain databases](maintain-databases.md) |

For recovery tasks see [Reconcile and recover](reconcile-and-recover.md). A standalone `python process_queue.py --stats-only` is also available in the plugin folder.

## Report an issue

Open a GitHub issue with your Stash, Plex and Stash2Plex versions, Docker or bare metal, the filtered `[Stash2Plex]` log lines (with `obfuscate_paths` on), and steps to reproduce. Redact tokens.
