# Configuration Reference

All Stash2Plex settings are configured in the Stash UI under **Settings > Plugins > Stash2Plex**.

This document covers every setting, its purpose, default value, and when you might want to change it.

---

## Settings window

Stash lists every plugin setting in one long column, and shows settings you
haven't set as off or 0 even when their default is on. The **Settings** button
beside Stash2Plex in **Settings > Plugins** opens a window instead:

- **Tabs:** Plex, What to sync, Collections, Matching, Reconcile and Advanced.
  Each setting shows its real value, or its default when you haven't set it.
  Settings that depend on another (for example the sync toggles on Enable
  Field Sync) are greyed out while it is off.
- **Sign in with Plex:** opens plex.tv to approve Stash2Plex, then lists your
  servers. Each server's addresses are tried *from Stash*, since that is where
  syncing happens, and the reachable ones can be picked with one click. The
  token saved is that server's, not your account password.
- **Check connection:** tests the address and token in the window from Stash.
- **Libraries to sync to:** the server's libraries with their folders, as
  check boxes. Ticking none searches every library.
- **Sync now:** beside each movie library the plugin searches, runs
  Sync All Scenes for that library alone, as a background job in Stash's job
  list. Save your changes first: the job uses the saved settings.
- **Detect from Plex and Stash:** reads a few files from each chosen library,
  finds them in Stash by file name, and suggests
  [plex_unmatched_path_map](#plex_unmatched_path_map) rules where the paths
  start differently. **Add** puts a rule in the path map.

Nothing is stored until you click **Save**, and the window saves through
Stash's own settings, so the plain list (still there under **All settings as a
list**) always agrees with it.

Sign-in talks to plex.tv from your browser; everything that talks to your Plex
server goes through the plugin, using Stash's `runPluginOperation`. The window
was built and tested on Stash v0.32; on a Stash whose plugin API lacks what it
uses, the button doesn't appear and the plain list works as before. After
installing or updating the plugin, reload the Stash page once so it loads.

---

## Required Settings

These settings have no usable defaults and must be configured before Stash2Plex will work.

### plex_url

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | Yes |
| Default | (none) |

**Description:** URL of your Plex Media Server.

**Format:** `http://hostname:32400` or `https://hostname:32400`

**Examples:**

| Setup | URL |
|-------|-----|
| Local network | `http://192.168.1.100:32400` |
| Docker container name | `http://plex:32400` |
| Docker to host machine | `http://host.docker.internal:32400` |
| Remote server | `http://plex.example.com:32400` |

**Note:** The URL must be reachable from your Stash server. If Stash runs in Docker, use container networking or `host.docker.internal`.

---

### plex_token

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | Yes |
| Default | (none) |

**Description:** Your Plex authentication token (X-Plex-Token).

**Format:** Alphanumeric string, typically 20+ characters.

**How to get:** See [Finding Your Plex Token](#finding-your-plex-token) below.

**Security note:** Treat this like a password. Do not share it or commit it to version control.

---

## Recommended Settings

### plex_library

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | No |
| Default | (empty) |

**Description:** Name of the Plex library (or libraries) to search for matches.

**Examples:** `Adult`, `Movies`, `Adult, Movies, TV Shows`

**Behavior:**
- **Single library:** `Adult` — searches only that library (fastest)
- **Multiple libraries:** `Adult, Movies` — searches each listed library in order
- **When empty:** Stash2Plex searches ALL libraries (slowest, may find wrong matches)

**Recommendation:** Always set this to your target library name(s) for faster and more accurate matching.

---

## Behavior Settings

### enabled

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `true` |

**Description:** Enable or disable Stash2Plex.

**Use case:** Temporarily pause syncing without uninstalling the plugin. Useful during bulk imports or Plex maintenance.

---

### strict_matching

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `true` |

**Description:** How to handle multiple Plex matches for a scene.

**Behavior:**
- **When true:** Skip sync if multiple matches found (safer, prevents incorrect updates)
- **When false:** Sync to the first match found (may cause incorrect metadata updates)

**Recommendation:** Keep `true` unless you have unique filenames and are confident there won't be duplicate matches.

---

### full_path_matching

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `true` |

**Description:** Match scenes to Plex items by full file path, not just file name.

**Behavior:**
- **When true:** Plex items are first found by file name, then narrowed to the one whose full path is the Stash file. Paths are translated through [plex_unmatched_path_map](#plex_unmatched_path_map) when Plex and Stash see different paths.
  - If the title search only found a same-named file in another folder, the library is searched for the exact path.
  - A remembered match that turns out to be a same-named file in another folder is dropped and the scene is matched again.
  - When the same file is in several configured libraries, each copy is updated instead of the match being treated as ambiguous.
  - If no item has the exact path, matching falls back to file name, as before.
  - Paths compare with either slash. When the Plex or the Stash path is a Windows path (a drive letter such as `D:\` or a network share such as `\\nas\media`), case is ignored, as Windows does: `D:\Media\Scene.mp4` and `d:\media\scene.mp4` are the same file. Two Linux paths must match exactly, since Linux treats `Scene.mp4` and `scene.mp4` as different files.
  - Paths can only be compared when Plex's paths and the expected ones start with the same top folder (`/data/...` and `/data/...`, or `/mnt/...` after translation). If Plex mounts your media somewhere else and no path map says where, matching is by file name, as before, and no extra library searches are made. The log then says so once, with the path map rule to add when it can work one out from the two paths (for example `/mnt/media=>/data`).
- **When false:** Match by file name only (the behaviour before this setting existed). Same-named files in different folders count as ambiguous matches.

**Recommendation:** Keep `true`. Set `plex_unmatched_path_map` too if Plex and Stash mount your media at different paths.

**Cost:** a library search for the exact path happens only when a filename match is in the wrong folder of the same tree, and uses the plugin's library cache when it has one.

---

### plex_unmatched_path_map

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | No |
| Default | (empty) |
| Shown in Stash as | Plex Path Map |

**Description:** Path prefix translations for when Plex and Stash see the same files under different paths (for example, separate Docker volume mounts).

**Format:** `/plex/prefix=>/stash/prefix; /plex2=>/stash2`

**Used by:** full path matching, the "missing from Plex" reconciliation pre-filter, and the path sent to Plex when triggering a scan.

**Example:** Stash sees a pooled `/data` mount, and Plex sees the same files on two disks:

```
/mnt/disk1=>/data; /mnt/disk2=>/data
```

For full path matching every rule whose Stash prefix fits is tried, so both disks are checked. Prefixes are compared ignoring case when the path or the prefix is a Windows path, and exactly for Linux paths. Once a rule translates a path, the untranslated Stash path no longer counts as a match: a file Plex has at `/data/...` in this example is a different file.

---

### preserve_plex_edits

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `false` |

**Description:** How to handle fields that already have values in Plex.

**Behavior:**
- **When true:** Only update empty fields in Plex (preserves your manual edits)
- **When false:** Overwrite Plex values with Stash values (Stash is the source of truth)

**Use case:** Set to `true` if you manually edit metadata in Plex and want to keep those edits. Set to `false` if Stash should always be the authoritative source.

---

## Performance Settings

### max_retries

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `5` |
| Range | 1-20 |

**Description:** Maximum retry attempts for failed sync jobs.

**Behavior:** After this many retries, jobs move to the dead letter queue for manual review.

**When to change:**
- **Increase** if your network is unreliable or Plex server occasionally goes offline
- **Decrease** if you want faster feedback on permanent failures

**Note:** Stash2Plex uses exponential backoff between retries (5s, 10s, 20s, 40s, 80s), so 5 retries covers several minutes of transient failures.

---

### poll_interval

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `30` |
| Range | 0.1-60 |

**Description:** Seconds between queue processing cycles.

**When to change:**
- **Lower value** (e.g., 5): Faster syncing, but more CPU usage
- **Higher value** (e.g., 60): More resource-friendly, but slower syncing

**Recommendation:** 30 seconds is good for most users. Lower if you want near-instant sync, higher if running on low-power hardware.

---

### connect_timeout

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `5` |
| Range | 1-30 |

**Description:** Seconds to wait for initial Plex connection.

**When to change:**
- **Increase** if Plex is on a slow network or remote server
- **Decrease** if you want faster failure detection

---

### read_timeout

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `30` |
| Range | 5-120 |

**Description:** Seconds to wait for Plex API responses.

**When to change:**
- **Increase** if you have large libraries that take long to search
- **Decrease** if you want faster failure detection on a fast local network

---

### max_tags

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `100` |
| Range | 10-500 |

**Description:** Maximum number of tags/genres to sync per Plex item.

**Behavior:** When a scene has more tags than this limit, the list is truncated and a warning is logged. Plex has no documented limit on genres.

**When to change:**
- **Increase** if you have scenes with very many tags and want them all synced
- **Decrease** if you want cleaner genre lists in Plex

---

### job_delay_ms

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Required | No |
| Default | `150` |
| Range | 0-5000 |

**Description:** Milliseconds to wait after each synced scene, in both the
background worker and the Process Queue task.

**Behavior:** The pause was added in 1.3.3 because, without it, large batch
syncs tripped the circuit breaker with Plex read timeouts after about 160
items. Each scene's own work takes roughly 0.1-0.2 seconds, so the default
pause makes up about 40% of a large sync's time. A value outside 0-5000 is
clamped, and one that isn't a number means 150, with a warning either way.
The older `STASH2PLEX_BATCH_JOB_DELAY_SECS` environment variable still
overrides this for the Process Queue task when it is set.

**When to change:**
- **Lower it, down to 0,** for faster large syncs when Plex keeps up. Watch
  the log for read timeouts or circuit breaker messages.
- **Raise it** if a large sync trips the circuit breaker

---

### trigger_plex_scan

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `false` |

**Description:** Trigger a Plex library scan when Stash identifies a new scene.

**Behavior:**
- **When true:** Stash2Plex tells Plex to scan the library when a `Scene.Create.Post` event fires, ensuring Plex discovers newly added files before metadata sync occurs.
- **When false:** Plex must discover files through its own scan schedule.

**Use case:** Enable if you add media files via Stash and want Plex to pick them up immediately without waiting for Plex's scheduled scan.

**Note:** This only triggers on new scene creation, not on scene updates. The scan is non-blocking and does not delay metadata syncing.

---

### show_sync_buttons

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `true` |

**Description:** Show the **Sync to Plex** button in a scene's toolbar and the **Sync N scenes to Plex** button that appears while scenes are selected in a scene list.

**Behavior:**
- **When true (or never set):** both buttons are shown.
- **When false:** both buttons are hidden. The plugin's tasks and hooks work as before.

**Note:** Stash's plain settings list shows a switch that was never saved as off, but the buttons stay on until it is saved as off. The change takes effect without reloading the page.

---

## Reconciliation Settings

### reconcile_interval

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | No |
| Default | `never` |
| Values | `never`, `hourly`, `daily`, `weekly` |

**Description:** How often Stash2Plex automatically checks for metadata gaps between Stash and Plex.

**Behavior:**
- **`never`** (default): Auto-reconciliation is disabled. Use manual reconciliation tasks instead.
- **`hourly`**: Check every hour.
- **`daily`**: Check every 24 hours.
- **`weekly`**: Check every 7 days.

**How it works:** Since Stash plugins are invoked per-event (not long-running), Stash2Plex uses a check-on-invocation pattern: each plugin run checks a state file to determine if reconciliation is due. It also runs on Stash startup if more than 1 hour has passed since the last run (using the `reconcile_scope` setting).

**What it detects:**
- **Empty metadata:** Plex item has no metadata but Stash scene does
- **Stale syncs:** Stash scene was updated after the last sync
- **Missing items:** Stash scene has no Plex match

Detected gaps are automatically enqueued for sync through the normal queue pipeline.

---

### reconcile_scope

| Property | Value |
|----------|-------|
| Type | STRING |
| Required | No |
| Default | `24h` |
| Values | `all`, `24h`, `7days` |

**Description:** Default scope for auto-reconciliation (how far back to check).

**Behavior:**
- **`all`**: Check every scene whose file is in your Plex libraries, starting from Plex's list of files (slowest, most thorough; doesn't look for scenes missing from Plex)
- **`24h`** (default): Check scenes updated in the last 24 hours (fastest, good for regular intervals)
- **`7days`**: Check scenes updated in the last 7 days (balanced)

**Note:** This only applies to auto-reconciliation. Manual reconciliation tasks ("Reconcile Library (All)", "Recent", "Last 7 Days") have their own fixed scopes.

---

### reconcile_missing

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `true` |

**Description:** Include "missing from Plex" detection in reconciliation.

**Behavior:**
- **When true** (default): Reconciliation detects scenes in Stash that have no matching item in Plex. Only the date-limited scopes (Recent, Last 7 Days) do this; the whole-library scopes start from Plex's files, so every scene they check is in Plex.
- **When false**: Skip missing-item detection entirely. Only detects empty metadata and stale syncs.

**Use case:** Disable if your Stash library is a superset of your Plex library (i.e., Stash has scenes that intentionally aren't in Plex). This prevents "missing" gaps from flooding your queue with scenes that will never match.

---

## Internal Settings

These settings are not exposed in the Stash UI but are recognized by the code. Advanced users can set them by modifying the plugin configuration directly.

### strict_mode

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Default | `false` |

**Description:** How to handle invalid metadata.

- **When true:** Reject invalid metadata (job fails validation)
- **When false:** Sanitize invalid metadata (remove control characters, truncate long strings)

**Default behavior:** Stash2Plex sanitizes metadata automatically, so most users never need this.

**Note:** As of v1.1.2, sanitization messages (for cleaning invisible characters) log at debug level instead of warning level, reducing false error noise in Stash logs.

---

### dlq_retention_days

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Default | `30` |

**Description:** Days to keep failed jobs in the dead letter queue before automatic cleanup.

---

### db_maintenance_interval_days

| Property | Value |
|----------|-------|
| Type | NUMBER |
| Default | `7` |
| Range | `0`-`365` |

**Description:** Days between automatic database maintenance runs. `0` disables the automatic runs; the **Database Maintenance** task still works on demand.

**What it does:** Deletes acked queue rows older than 7 days and failed queue rows older than `dlq_retention_days`, removes old DLQ entries, expires and trims the Plex and match caches, deletes leftover pre-v1.6.18 `cache/cache` and `cache/match_cache` folders, then compacts the databases (`VACUUM`) only when at least 10 MB and 25% of a file is free space and the disk has room. Pending and in-progress jobs are never touched.

**When it runs:** Only from tasks, never from hooks: after a `Process Queue` drain (and after the auto-reconcile check) once the interval has passed. It skips quietly when another Stash2Plex process is draining the queue or running.

---

## Debug & Privacy Settings

### debug_logging

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `false` |

**Description:** Enable verbose step-by-step debug logging.

**Behavior:** When enabled, Stash2Plex logs detailed information about:
- Queue polling and circuit breaker state
- Title search queries and result counts
- File matching decisions and confidence scoring
- Metadata field comparisons (current vs new values)
- Cache hits and misses

**Warning:** This produces large volumes of log output. Enable only when troubleshooting a specific problem, run for a few sync cycles, then disable.

---

### obfuscate_paths

| Property | Value |
|----------|-------|
| Type | BOOLEAN |
| Required | No |
| Default | `false` |

**Description:** Replace file paths in logs with deterministic word substitutions for privacy.

**Behavior:** When enabled, file paths like `/media/videos/scene.mp4` are replaced with random word combinations in log output. The substitutions are deterministic within a session (same path always maps to same words), so you can still correlate log entries.

**Use case:** Enable when sharing logs publicly (e.g., GitHub issues) to avoid exposing your file structure.

---

## Field Sync Settings

Control which metadata fields sync from Stash to Plex. All toggles are **enabled by default**.

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `sync_master` | boolean | `true` | Master toggle - when OFF, no fields are synced |
| `sync_studio` | boolean | `true` | Sync studio name to Plex |
| `sync_summary` | boolean | `true` | Sync summary/details to Plex |
| `sync_tagline` | boolean | `true` | Sync tagline to Plex |
| `sync_date` | boolean | `true` | Sync release date to Plex |
| `sync_performers` | boolean | `true` | Sync performers as Plex actors |
| `performer_photos` | string | `auto` | Give performers a photo Plex can show (see below) |
| `sync_tags` | boolean | `true` | Sync tags as Plex genres |
| `sync_poster` | boolean | `true` | Sync poster image to Plex |
| `sync_background` | boolean | `true` | Sync background/fanart image to Plex (the scene's screenshot) |
| `sync_collection` | boolean | `true` | Add to Plex collection based on studio name |

### Toggle Behavior

- **Toggle OFF:** Field is skipped entirely. Plex keeps its existing value.
- **Toggle ON + empty value:** Field is cleared in Plex (Stash value is authoritative).
- **Toggle ON + `preserve_plex_edits`:** Existing Plex values are preserved if present.

### Common Use Cases

**Sync only core metadata (skip images and collections):**

```yaml
sync_poster: false
sync_background: false
sync_collection: false
```

**Sync only performers (for cast-focused libraries):**

```yaml
sync_studio: false
sync_summary: false
sync_tagline: false
sync_date: false
sync_tags: false
sync_poster: false
sync_background: false
sync_collection: false
# sync_performers defaults to true
```

**Disable all syncing temporarily:**

```yaml
sync_master: false
```

> **Note:** Title and file path are always synced (required for matching) and cannot be toggled off.

### performer_photos

| Property | Value |
|----------|-------|
| Type | string |
| Default | `auto` |
| Options | `auto`, `stash-box`, `off` |

Plex shows a performer's photo by fetching it from the address stored with the
performer, and it refuses addresses on the local network. A photo that points
at Stash (`http://192.168.1.10:9999/performer/1/image`, as some Plex agents
set) is kept but never shown.

When a scene syncs, each of its performers whose photo Plex can't show, or who
has none, gets one Plex can:

1. **From a stash-box site.** If the performer is linked to StashDB, FansDB,
   JAVStash, ThePornDB or another stash-box site set up in Stash (Settings ›
   Metadata Providers), their photo on that site is used. Sites are tried in
   the order Stash lists them, using the API keys saved there.
2. **Uploaded from Stash** (`auto` only). Otherwise the performer's photo in
   Stash is uploaded into Plex. Plex has no upload for performers, so the photo
   is stored as an extra poster of the scene being synced; the scene keeps its
   own poster. Plex then reads the photo from its own storage. If that scene is
   later removed from Plex, the photo goes with it, and the next sync of another
   scene with the performer puts it back. The upload happens only when every
   site the performer is linked to has answered; if a site or Plex doesn't
   answer, the performer is tried again on a later sync.

Before a photo is used, Plex is asked to load it, so an address Plex can't
fetch is never stored. A photo Plex can already show is left alone, whoever
set it, including one set through another library: Plex keeps one photo per
performer name across the whole server, so a photo set through one scene
appears in every library.

With `preserve_plex_edits` on, a scene's performer list in Plex is kept as it
is, but the photos of the performers on it are still fixed.

- **auto:** stash-box photo, or else upload the Stash photo.
- **stash-box:** stash-box photos only; nothing is uploaded.
- **off:** performer photos are left as they are.

Performers without a photo in Stash (Stash's grey silhouette) are not given
one. Lookups are remembered in `performer_photos.json` in the plugin's data
folder, so each performer is looked up about once a month, not on every sync.
A value other than these three is logged as a warning and treated as `auto`.

### poster_style

| Property | Value |
|----------|-------|
| Type | string |
| Default | `fit` |
| Options | `fit`, `crop` |

How a scene's screenshot becomes its poster. Plex shows posters in portrait
(2:3), and Stash screenshots are usually landscape.

- **fit:** the whole screenshot, centred on a blurred and darkened copy of
  itself. Nothing is cut off.
- **crop:** the screenshot is uploaded as it is and Plex crops the middle of it.
  This was the only behaviour before `poster_style` existed.

`fit` needs the Pillow package. The plugin installs it during task runs
(never from hooks) when a setting needs it. If Pillow can't be installed, the
plugin logs a warning, uploads screenshots as they are, and tries again a day
later.

A value other than `fit` or `crop` is logged as a warning and treated as `fit`.

### poster_backdrop_visibility

| Property | Value |
|----------|-------|
| Type | number (percent) |
| Default | `25` |
| Range | `0` to `100` |

With `poster_style` set to `fit`, how much of the blurred backdrop shows
around the screenshot: `0` makes it black, `100` shows the blurred screenshot
at full brightness. It does nothing with `crop`.

A value outside 0 to 100 is logged as a warning and moved to the nearest end;
one that isn't a number is logged and treated as `25`. Posters already in Plex
change only when their scenes are synced again.

---

## Collection Settings

With `sync_collection` on, each scene is put in a Plex collection named after
its studio. These settings name those collections and fill in their details.
They do nothing when `sync_collection` is off.

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| `collection_site_prefix` | string | empty | Text in front of the studio collection's name |
| `collection_network` | boolean | `false` | Also add scenes to a collection for the studio's parent studio |
| `collection_network_prefix` | string | empty | Text in front of the network collection's name |
| `collection_details` | boolean | `true` | Fill in collection summary and poster from Stash |
| `collection_text_posters` | boolean | `false` | Name poster for studios without a usable logo |
| `collection_sort_ignore_prefix` | boolean | `false` | Sort prefixed collections by the name alone |

### Prefixes

A prefix tells studio collections apart from other collections, and network
collections from studio collections. With `collection_site_prefix: Site:` and
`collection_network_prefix: Network:`, a scene from Brazzers Exxtra goes in
`Site: Brazzers Exxtra` and `Network: Brazzers`. A space is added after the
prefix if it doesn't end in one.

The network is the studio's **parent** studio in Stash. Studios without a
parent get no network collection.

Changing a prefix moves scenes to the newly named collections at their next
sync. Run a full sync to move them all at once. Once empty, an old collection
is deleted if the plugin dressed it and it shows no summary, poster or sort
title set in Plex. Otherwise, delete it in Plex.

**Your own collections stay.** A scene is taken out of a collection only when
the collection is one the plugin makes and the scene no longer belongs in it.
A collection counts as the plugin's when:

- its name starts with `collection_site_prefix` or `collection_network_prefix`,
- its name is the name of a studio in Stash (the names used with no prefix, and
  by earlier versions), or
- the plugin has dressed it (see `collection_art.json` below).

Any other collection on a scene, such as one you made in Plex or one an older
tool made, is left alone. A collection named with a prefix you no longer use
counts only if the plugin dressed it; delete others in Plex. If Stash can't be
reached, the scene keeps its other collections until the next sync.

### Summary and poster

With `collection_details` on, the plugin looks up each studio in Stash once per
run:

- **Summary:** the studio's description.
- **Poster:** the studio's logo, centred on a coloured 2:3 card. Logos Pillow
  can't read (SVG, for example) are skipped, or replaced by a name card when
  `collection_text_posters` is on.

The plugin never replaces a summary or poster you set in Plex. It writes a
summary only when the collection has none, and uploads a poster only when the
collection shows Plex's tiled default. When the plugin's own poster or summary
is still in place and the studio's logo or description changes in Stash, it
updates them.

`collection_details` is on by default. At their next sync, existing studio
collections with no summary and Plex's tiled poster get both from Stash. Turn
the setting off to leave collections as they are.

Plex keeps a separate collection in each library, so a studio with scenes in
two libraries has two collections, each dressed on its own. With
`preserve_plex_edits` on, scenes keep the collections they are in, and those
collections are still dressed.

Posters need the Pillow package; see [poster_style](#poster_style) for how it
is installed. Without it, collections keep Plex's poster and still get their
summary.

Name posters use Pillow's built-in font for plain Latin names. For other
letters (accents, Cyrillic, Chinese, Japanese and so on), they use a system
font that has them: DejaVu, Noto, Liberation, Arial, Noto CJK or Droid Sans
Fallback. If none is installed, that collection keeps Plex's poster. In a
Docker image, installing `fonts-dejavu` or `fonts-noto-cjk` adds them.

**What the plugin wrote** is recorded per library in `collection_art.json` in
the plugin's data folder (`STASH_PLUGIN_DATA` if Stash sets it, otherwise
`data` in the plugin folder). That record is how it tells its own poster and
summary from yours. If the file is deleted, the plugin treats the posters it
uploaded as yours and stops updating them. It picks up summaries that still
match Stash again. An unreadable file is renamed to `collection_art.json.bad`
and a new one is started.

### Sort order

Plex sorts collections by title, so prefixed collections group together:
all `Network:` collections, then all `Site:` ones. With
`collection_sort_ignore_prefix` on, the plugin sets each prefixed collection's
sort title to the name alone, and `Network: Brazzers` sorts beside
`Site: Brazzers Exxtra`. A sort title you set in Plex is kept.

---

## Example Configurations

### Basic Setup (Most Users)

```yaml
plex_url: "http://192.168.1.100:32400"
plex_token: "your-plex-token"
plex_library: "Adult"
enabled: true
```

### Preserve Plex Edits (Manual Editors)

For users who manually edit metadata in Plex and want to keep those edits:

```yaml
plex_url: "http://192.168.1.100:32400"
plex_token: "your-plex-token"
plex_library: "Adult"
preserve_plex_edits: true
strict_matching: true
```

### Relaxed Matching (Unique Filenames)

For users with unique filenames who want sync even when multiple matches exist:

```yaml
plex_url: "http://192.168.1.100:32400"
plex_token: "your-plex-token"
plex_library: "Adult"
strict_matching: false
preserve_plex_edits: false
```

### Unreliable Network

For remote Plex servers or unstable connections:

```yaml
plex_url: "http://remote-plex.example.com:32400"
plex_token: "your-plex-token"
plex_library: "Adult"
max_retries: 15
connect_timeout: 15
read_timeout: 60
```

### Docker Setup

When both Stash and Plex run in Docker on the same network:

```yaml
plex_url: "http://plex:32400"  # Container name
plex_token: "your-plex-token"
plex_library: "Adult"
```

---

## Validation Rules

Stash2Plex validates your configuration on startup. Invalid settings log errors and may disable the plugin.

| Setting | Validation |
|---------|------------|
| plex_url | Must start with `http://` or `https://` |
| plex_token | Minimum 10 characters |
| max_retries | Must be 1-20 |
| poll_interval | Must be 0.1-60 |
| connect_timeout | Must be 1-30 |
| read_timeout | Must be 5-120 |
| max_tags | Must be 10-500 |
| job_delay_ms | 0-5000; other values are clamped (not an error) |
| reconcile_interval | Must be one of: never, hourly, daily, weekly |
| reconcile_scope | Must be one of: all, 24h, 7days |
| collection_site_prefix, collection_network_prefix | Text; one space is added after a non-empty prefix |
| poster_style | `fit` or `crop`; anything else logs a warning and uses `fit` |

---

## Finding Your Plex Token

1. Sign into Plex Web App
2. Browse to any library item
3. Click the "..." menu > "Get Info" > "View XML"
4. Look for `X-Plex-Token=` in the URL
5. Copy the token value (everything after the `=`)

**Alternative method:** Check your Plex config at:
- **Linux:** `~/.config/Plex Media Server/Preferences.xml`
- **macOS:** `~/Library/Application Support/Plex Media Server/Preferences.xml`
- **Windows:** `%LOCALAPPDATA%\Plex Media Server\Preferences.xml`

Look for `PlexOnlineToken` in the file.

---

## Common Configuration Issues

| Error Message | Cause | Solution |
|---------------|-------|----------|
| "plex_url must start with http:// or https://" | Missing or malformed URL | Add `http://` prefix |
| "plex_token is required" | Missing or too-short token | Get token from Plex (see above) |
| "Connection refused" | Wrong URL or Plex not running | Verify URL and Plex status |
| "Unauthorized" | Invalid token | Get fresh token from Plex |
| "Library not found" | Wrong library name | Check exact name in Plex (case-sensitive) |

For more help, see [Troubleshooting](troubleshoot.md).
