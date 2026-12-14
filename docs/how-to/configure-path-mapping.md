# How to configure path mapping

Goal: let Stash2Plex find the same file in Plex and Stash when each sees it under a different folder. Setting reference: [`plex_unmatched_path_map`](../reference/configuration.md#plex_unmatched_path_map).

## Detect rules automatically

1. **Settings > Plugins**, filter for `Stash2Plex`, expand it and click **Settings**.
2. On the **Plex** tab, tick the libraries to sync.
3. On the **Matching** tab, click **Detect from Plex and Stash**. It reads a few files from each library and finds them in Stash by file name.
4. Click **Add** on each suggested rule, then **Save**.

## Write a rule by hand

Format is `plex_prefix=>stash_prefix`, with `;` between rules:

```
/plex=>/stash; /plex2=>/stash2
```

Example: Plex sees `/media/videos/a.mp4`, Stash sees `/data/videos/a.mp4`. Use `/media=>/data`.

One Stash prefix may map to several Plex prefixes. Every rule is tried.

## Check that it works

1. Open a scene in Stash and click **Sync to Plex**.
2. In **Settings > Logs**, filter `[Stash2Plex]`. A match logs `Found:`. A path mismatch logs `PlexNotFound`.

## Alternative: mount media at the same path

Mount the media at the same path in both containers and no map is needed:

```yaml
services:
  stash:
    volumes: ["/mnt/media:/media"]
  plex:
    volumes: ["/mnt/media:/media"]
```

## Notes

- The map is also used by **Sync All Scenes**, **Reconcile Library (All)** and **Reconcile Missing Metadata Only** to find Plex's files in Stash.
- Plex's scanner skips files whose names begin with `Extra`, `Bonus` or `Sample`. Plex never lists them, so they cannot be matched. Rename the file and rescan Plex.
- If the file is not in Plex yet, scan the library in Plex, then run **Retry Not-Found Entries** (see [Reconcile and recover](reconcile-and-recover.md)).
