# Stash2Plex v2 — Docker Deployment Guide

Stash2Plex v2 runs as a lightweight, pull-only FastAPI service implementing the **Plex Custom Metadata Provider** protocol (Plex Media Server 1.43.1+). Plex queries Stash2Plex on demand for scene matching, metadata, and proxied artwork.

## Quick Start (Docker Compose)

1. Create a `.env` file (or export the required variables) alongside `docker-compose.yml`:

   ```dotenv
   S2P_STASH_URL=http://host.docker.internal:9999
   S2P_STASH_API_KEY=your-stash-api-key
   ```

2. Optionally create `./provider_config/provider.yml` for advanced settings such as `path_rules`:

   ```yaml
   path_rules:
     - name: media
       plex_pattern: "^/media/plex/(.*)"
       stash_pattern: "/data/stash/\\1"
   ```

3. Start the provider:

   ```bash
   docker compose up -d --build
   ```

4. Verify it is healthy:

   ```bash
   curl http://localhost:9090/health
   ```

## Environment Variables (`S2P_*`)

Environment variables take precedence over `/config/provider.yml`.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `S2P_STASH_URL` | Yes | — | Base URL of your Stash instance (e.g. `http://host.docker.internal:9999`). |
| `S2P_STASH_API_KEY` | Yes | — | Stash API key (`Settings -> Security -> API Key`). |
| `S2P_COLLECTION_SOURCE` | No | `studio` | Plex Collection mapping source: `studio`, `groups`, or `none`. |
| `S2P_PLEX_LIBRARY_ROOTS` | No | `""` | Comma-separated or JSON list of Plex library root paths stripped before relative-path matching. |
| `S2P_PUBLIC_URL` | No | `""` | External base URL used to build image proxy links (e.g. `http://192.168.1.10:9090`). Falls back to the incoming request base URL if unset. |
| `S2P_API_KEY` | No | `""` | Optional shared secret required via `X-Api-Key` or `Authorization: Bearer <key>` on all routes except `/health`. |
| `S2P_LOG_LEVEL` | No | `info` | Logging verbosity (`debug`, `info`, `warning`, `error`). |
| `S2P_CACHE_DIR` | No | `/cache` | Persistent disk cache directory for Stash metadata lookups. |
| `S2P_CACHE_TTL_SECONDS` | No | `300` | Cache TTL in seconds. |
| `S2P_MAX_CONCURRENT_STASH_REQUESTS` | No | `8` | Maximum concurrent requests to Stash. |
| `S2P_STASH_TIMEOUT_SECONDS` | No | `10.0` | HTTP timeout for Stash GraphQL and image requests. |
| `S2P_GAP_HISTORY_LIMIT` | No | `500` | Maximum unmatched-media gap entries retained in memory for `GET /gaps`. |

> **Linux host networking:** `docker-compose.yml` configures `extra_hosts: ["host.docker.internal:host-gateway"]` so `http://host.docker.internal:9999` resolves to the host machine on Linux as well as macOS/Windows.

## Registering in Plex Media Server (PMS 1.43.1+)

1. Open **Plex Web** -> **Settings** -> **Manage** -> **Metadata Agents** (or **Custom Metadata Providers**).
2. Add a new **Custom Metadata Provider** pointing to the provider's base URL, for example:
   - Same host: `http://localhost:9090`
   - Remote / Docker network: `http://<provider-host>:9090`
   - Plex fetches `GET /` to read the `MediaProvider` manifest (`tv.plex.agents.custom.stash2plex`).
3. Edit your Movie library (or create a new Movie library), open **Advanced**, and select **Stash2Plex** as the **Agent** and **Scanner** (Plex Movie Scanner).
4. Scan library files or refresh metadata. Unmatched files are recorded in `GET /gaps` for inspection.
