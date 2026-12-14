# How to install and upgrade Stash2Plex

Requires Stash v0.32 or later and Plex Media Server. For a guided first run, see the [tutorial](../tutorials/first-sync.md).

## Install from the plugin list

1. **Settings > Plugins > Available Plugins**: install **PythonDepManager**, then **Stash2Plex**.
2. Click **Reload Plugins** and hard-refresh the browser.
3. Filter the plugin list for `Stash2Plex`, expand it and click **Settings**.
4. Use **Sign in with Plex**, choose your library, then **Save**.

## Install manually

```bash
cd ~/.stash/plugins        # Docker: /root/.stash/plugins or /config/plugins
git clone https://github.com/trek-e/Stash2Plex.git
```

Then **Settings > Plugins > Reload Plugins**. The folder must contain `Stash2Plex.yml` and `Stash2Plex.py`.

## Install Python dependencies by hand

Only needed if PythonDepManager is unavailable and the automatic pip fallback fails. Use the exact command shown in the error. It uses the same Python as Stash. Under Docker, run it inside the container (`docker exec -it stash /bin/sh`).

## Upgrade

1. Update Stash2Plex in **Settings > Plugins > Installed Plugins** (or `git pull` / replace the folder for a manual install).
2. Click **Reload Plugins**.
3. Hard-refresh the browser so the new settings window and toolbar buttons load.
4. Check the version in the plugin list. Release notes are in the [changelog](https://github.com/trek-e/Stash2Plex/blob/main/CHANGELOG.md).

## After upgrading Stash itself

Stash v0.32 moved to React 18 (#7276). After upgrading Stash, reload plugins and hard-refresh the browser. If the **Settings** button or **Sync to Plex** button is missing, that is almost always a stale cached page.

Stash v0.32 also replaced the old security tripwire with a 403 response, controlled by `public_whitelist` and `trusted_proxies` (#7085). If Stash2Plex cannot reach Stash and you see 403 errors, add the plugin's host to those Stash settings, or set the Stash URL override in the plugin settings. See [Data and environment](../reference/data-and-environment.md).

## Choose the Plex URL under Docker

| Setup | `plex_url` |
|-------|-----------|
| Same Docker network | `http://plex:32400` |
| Host network | `http://localhost:32400` |
| Different networks | `http://host.docker.internal:32400` or the host IP |

For differing media paths see [Configure path mapping](configure-path-mapping.md). Full settings: [Configuration reference](../reference/configuration.md).
