# Tutorial: Your first sync

In this tutorial you will install Stash2Plex, connect it to Plex, and sync one scene's metadata from Stash to Plex. It takes about 15 minutes. You need Stash v0.32 or later, a running Plex Media Server, and at least one scene in Stash whose file is also in a Plex library.

## 1. Install PythonDepManager and Stash2Plex

1. In Stash, open **Settings > Plugins > Available Plugins**.
2. Install **PythonDepManager**. It installs Stash2Plex's Python dependencies for you.
3. In the same list, install **Stash2Plex**.
4. Click **Reload Plugins**, then hard-refresh your browser (Ctrl/Cmd+Shift+R). Stash v0.32 moved to React 18, and a hard refresh makes sure the plugin's settings window loads.

## 2. Find Stash2Plex in the plugin list

Since Stash v0.32 the **Settings > Plugins** list is collapsible, filterable and sorted alphabetically.

1. Type `Stash2Plex` in the filter box.
2. Click the Stash2Plex entry to expand it.

You should see the plugin's version, its **Settings** button and its list of tasks.

## 3. Open the Settings button

Click **Settings** beside Stash2Plex. A window opens with tabs: Plex, What to sync, Collections, Matching, Reconcile and Advanced.

## 4. Sign in with Plex

1. On the **Plex** tab, click **Sign in with Plex** and approve Stash2Plex on plex.tv.
2. Pick your server from the list. Only addresses that Stash can reach are offered.
3. Tick the library or libraries to sync to.
4. Click **Check connection**. You should see a success message.

## 5. Detect the path map

Plex and Stash must be able to match the same file. If they see it under different folders (common with Docker), Stash2Plex needs a path map.

1. On the **Matching** tab, click **Detect from Plex and Stash**.
2. If rules are suggested, click **Add** on each one.
3. Click **Save**.

If nothing is suggested, the paths already agree and you can carry on.

## 6. Sync your first scene

1. Open a scene in Stash whose file is in your Plex library.
2. Click **Sync to Plex** in the toolbar, beside **Organized**.
3. Open **Settings > Tasks** and watch the job list. A background job runs and finishes.
4. Open the item in Plex. Its title, studio, performers and tags now match Stash.

If the item does not update, open **Settings > Logs** and filter by `[Stash2Plex]`. See [Troubleshoot](../how-to/troubleshoot.md).

## What you learned

You installed the plugin, connected it to Plex, mapped paths and synced a scene on demand. From here:

- Sync many scenes: select them in a scene list and click **Sync N scenes to Plex**, or run **Sync All Scenes to Plex** from the plugin's tasks.
- Automatic syncing happens on scene **identify**, not on ordinary manual edits. See [Matching and sync lifecycle](../explanation/matching-and-sync-lifecycle.md).
- [Configure path mapping](../how-to/configure-path-mapping.md)
- [Customize metadata and collections](../how-to/customize-metadata-and-collections.md)
- [Configuration reference](../reference/configuration.md)
