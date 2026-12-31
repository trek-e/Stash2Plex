# Configuration

Reference for every Stash2Plex v1.7.2 setting. Settings are declared in `Stash2Plex.yml`, validated by `Stash2PlexConfig` (`validation/config.py`) and edited in the **Settings** window (Settings → Plugins → Stash2Plex → *Settings*) or in Stash's plain plugin settings page. Unknown keys are ignored with a warning.

Requires Stash v0.32 or newer (scene file paths are read from `files { path }`).

## Validation behaviour

| Kind | Behaviour |
|------|-----------|
| Required | `plex_url` and `plex_token` — plugin refuses to start without them. |
| Hard range (`ge`/`le`) | Out-of-range value fails validation: `max_retries`, `poll_interval`, `max_tags`, `reconcile_batch_size`, `dlq_retention_days`. |
| Clamped | Out-of-range value is clamped with a warning: `connect_timeout`, `read_timeout`, `job_delay_ms`, `db_maintenance_interval_days`, `poster_backdrop_visibility`. Non-numbers fall back to the default. |
| Choice, lenient | Invalid value logs a warning and uses the default: `poster_style`, `performer_photos`. |
| Choice, strict | Invalid value fails validation: `reconcile_interval`, `reconcile_scope`. Empty means the default. |

## Plex tab

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| <span id="plex_url"></span>`plex_url` | string | *required* | Must start with `http://` or `https://`; trailing `/` removed. |
| <span id="plex_token"></span>`plex_token` | string | *required* | `X-Plex-Token`; at least 10 characters. Masked in the UI. |
| <span id="plex_library"></span>`plex_library` | string | empty (search all libraries) | One name or comma-separated list, e.g. `Adult, Movies`. |
| <span id="plex_unmatched_path_map"></span>`plex_unmatched_path_map` | string | empty | Path translation `'/plex/prefix=>/stash/prefix; /plex2=>/stash2'`. Every matching rule is tried. See [Configure Path Mapping](../how-to/configure-path-mapping.md). |

## What to sync tab

| Key | Type | Default | Range / choices | Depends on |
|-----|------|---------|-----------------|-----------|
| <span id="sync_master"></span>`sync_master` | bool | `true` | — | Master toggle for all fields below. |
| <span id="sync_studio"></span>`sync_studio` | bool | `true` | — | `sync_master` |
| <span id="sync_summary"></span>`sync_summary` | bool | `true` | — | `sync_master` |
| <span id="sync_tagline"></span>`sync_tagline` | bool | `true` | — | `sync_master` |
| <span id="sync_date"></span>`sync_date` | bool | `true` | — | `sync_master` |
| <span id="sync_performers"></span>`sync_performers` | bool | `true` | — | `sync_master` |
| <span id="performer_photos"></span>`performer_photos` | string | `auto` | `auto`, `stash-box`, `off` (`stashbox`, `_`/space variants normalised) | `sync_performers` |
| <span id="performer_disambiguation"></span>`performer_disambiguation` | bool | `false` | Append the Stash performer disambiguation in parentheses (`Mike (2)`) so Plex keeps same-named performers separate | `sync_performers` |
| <span id="sync_tags"></span>`sync_tags` | bool | `true` | — | `sync_master` |
| <span id="max_tags"></span>`max_tags` | int | `100` | 10–500 | `sync_tags` |
| <span id="sync_director"></span>`sync_director` | bool | `false` | Sync Stash `director` to Plex Movie `director` tags (comma/semicolon-separated names are split) | `sync_master` |
| <span id="sync_poster"></span>`sync_poster` | bool | `true` | — | `sync_master` |
| <span id="poster_style"></span>`poster_style` | string | `fit` | `fit`, `crop` | `sync_poster` |
| <span id="poster_backdrop_visibility"></span>`poster_backdrop_visibility` | int (%) | `25` | 0–100 (clamped) | `poster_style` = `fit` |
| <span id="sync_background"></span>`sync_background` | bool | `true` | — | `sync_master` |
| <span id="preserve_plex_edits"></span>`preserve_plex_edits` | bool | `false` | — | `true` = only fill fields empty in Plex; `false` = Stash wins. |

## Collections tab

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| <span id="sync_collection"></span>`sync_collection` | bool | `true` | Studio-named collections (needs `sync_master`). |
| <span id="collection_site_prefix"></span>`collection_site_prefix` | string | empty | `Site:` gives `Site: Brazzers`; exactly one trailing space is added. |
| <span id="collection_network"></span>`collection_network` | bool | `false` | Also add to a collection for the parent studio. |
| <span id="collection_network_prefix"></span>`collection_network_prefix` | string | empty | Prefix for network collections. |
| <span id="collection_details"></span>`collection_details` | bool | `true` | Fill collection summary and poster from the studio; never overwrites Plex edits. |
| <span id="collection_text_posters"></span>`collection_text_posters` | bool | `false` | Name-poster for studios without a logo. Needs `collection_details`. |
| <span id="collection_sort_ignore_prefix"></span>`collection_sort_ignore_prefix` | bool | `false` | Sort by name alone, ignoring the prefix. |

## Matching tab

| Key | Type | Default | Notes |
|-----|------|---------|-------|
| <span id="strict_matching"></span>`strict_matching` | bool | `true` | Skip when several Plex items match; `false` syncs anyway with a warning. |
| <span id="full_path_matching"></span>`full_path_matching` | bool | `true` | Prefer the Plex item whose full path is the Stash file and update every library holding it; `false` = file name only. |
| <span id="skip_not_found"></span>`skip_not_found` | bool | `false` | Silently skip scenes not in Plex instead of retrying (partial Plex libraries). |
| <span id="trigger_plex_scan"></span>`trigger_plex_scan` | bool | `false` | Trigger a Plex library scan when Stash identifies a scene Plex cannot find. |

## Reconcile tab

| Key | Type | Default | Choices |
|-----|------|---------|---------|
| <span id="reconcile_interval"></span>`reconcile_interval` | string | `never` | `never`, `hourly`, `daily`, `weekly` |
| <span id="reconcile_scope"></span>`reconcile_scope` | string | `24h` | `all`, `24h`, `7days` |
| <span id="reconcile_missing"></span>`reconcile_missing` | bool | `true` | Detect "missing from Plex"; only the Recent and Last 7 Days scopes look for these. |

## Advanced tab

| Key | Type | Default | Range | Notes |
|-----|------|---------|-------|-------|
| <span id="enabled"></span>`enabled` | bool | `true` | — | Master on/off. |
| <span id="stash_url"></span>`stash_url` | string | empty (auto-detect) | — | Override for the Stash URL used to fetch images. |
| <span id="stash_api_key"></span>`stash_api_key` | string | empty (auto-detect) | — | Stable credential for image fetches. Masked in the UI. |
| <span id="max_retries"></span>`max_retries` | int | `5` | 1–20 | Attempts before a job goes to the DLQ. |
| <span id="poll_interval"></span>`poll_interval` | float (s) | `1.0` | 0.1–60.0 | Seconds between queue polls. |
| <span id="connect_timeout"></span>`connect_timeout` | float (s) | `5` | 1–30 (clamped) | Alias of `plex_connect_timeout`. |
| <span id="read_timeout"></span>`read_timeout` | float (s) | `30` | 5–120 (clamped) | Alias of `plex_read_timeout`. |
| <span id="job_delay_ms"></span>`job_delay_ms` | int | `150` | 0–5000 (clamped) | Pause after each synced scene; `0` is fastest. The `STASH2PLEX_BATCH_JOB_DELAY_SECS` env var overrides it for Process Queue. |
| <span id="db_maintenance_interval_days"></span>`db_maintenance_interval_days` | int | `7` | 0–365 (clamped) | Auto maintenance after a queue drain; `0` = manual task only. |
| <span id="show_sync_buttons"></span>`show_sync_buttons` | bool | `true` | — | "Sync to Plex" buttons on scene pages and lists. |
| <span id="debug_logging"></span>`debug_logging` | bool | `false` | — | Very verbose; for troubleshooting logs only. |
| <span id="obfuscate_paths"></span>`obfuscate_paths` | bool | `false` | — | Replace paths in logs with random words. |

## Code-only settings

These exist in `Stash2PlexConfig` but are **not** declared in `Stash2Plex.yml` or shown in the UI, so they keep their defaults unless supplied programmatically.

| Key | Type | Default | Range | Purpose |
|-----|------|---------|-------|---------|
| <span id="strict_mode"></span>`strict_mode` | bool | `false` | — | `true` rejects invalid metadata; `false` sanitises and continues. |
| <span id="dlq_retention_days"></span>`dlq_retention_days` | int | `30` | 1–365 | Age after which maintenance prunes DLQ entries. |
| <span id="reconcile_batch_size"></span>`reconcile_batch_size` | int | `100` | 10–1000 | Plex-matching batch size during reconciliation. |
| <span id="stash_session_cookie"></span>`stash_session_cookie` | string | none | — | Session cookie for authenticated image fetching, normally auto-detected from Stash's connection. |

## Source files

- [`Stash2Plex.yml`](https://github.com/trek-e/Stash2Plex/blob/main/Stash2Plex.yml): setting declarations.
- `validation/config.py`: model, defaults and ranges ([API](api/validation.md)).
- `ui/stash2plex-settings.js`: tab layout and dependent-setting greying.
