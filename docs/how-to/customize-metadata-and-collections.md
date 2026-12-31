# How to customize metadata and collections

All settings live in the **Settings** window (Settings > Plugins > Stash2Plex > **Settings**). Full tables: [Configuration reference](../reference/configuration.md).

## Sync only some fields

1. Open the **What to sync** tab.
2. Make sure the master toggle (`sync_master`) is on.
3. Switch off fields you don't want (`sync_studio`, `sync_summary`, `sync_tagline`, `sync_date`, `sync_performers`, `sync_tags`, `sync_poster`, `sync_background`, `sync_collection`), or turn on optional fields like `sync_director` (for Plex Movie libraries).
4. **Save**.

## Keep edits you made in Plex

Turn on `preserve_plex_edits`. Fields that already have a value in Plex are not overwritten.

## Group items into studio collections

1. Open the **Collections** tab and keep `sync_collection` on.
2. Set `collection_site_prefix`, for example `Site:`, to get `Site: Brazzers`.
3. To add a parent-studio collection, turn on `collection_network` and set `collection_network_prefix`, for example `Network:`.
4. Optional: `collection_text_posters` gives studios without a logo a name poster. `collection_sort_ignore_prefix` sorts `Site: Brazzers` under B.

## Change how posters look

Set `poster_style` to `fit` (whole screenshot on a blurred backdrop) or `crop`. With `fit`, `poster_backdrop_visibility` (0 to 100) controls how bright the backdrop is.

## Choose performer photos

`performer_photos`: `auto` (stash-box photo, else upload from Stash), `stash-box`, or `off`.

`performer_disambiguation` (off by default): appends the Stash disambiguation to the performer name, for example `Mike (2)`, so Plex keeps same-named performers separate instead of merging them into one actor.

## Apply changes to already-synced scenes

Settings only affect new syncs. To re-push metadata:

1. Run **Clear Match Cache** from the plugin's tasks.
2. Select the scenes in a list and click **Sync N scenes to Plex**, or run **Force Sync All Scenes to Plex** (with `preserve_plex_edits` off). Both re-queue scenes even if synced before.

## Hide the toolbar buttons

Turn off `show_sync_buttons` to hide **Sync to Plex** and **Sync N scenes to Plex**.
