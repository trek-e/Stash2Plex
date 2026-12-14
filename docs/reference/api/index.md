# API Overview

Auto-generated reference for the Stash2Plex v1.7.2 Python modules (docstrings rendered by mkdocstrings).

| Module | Description |
|--------|-------------|
| [sync_queue](sync_queue.md) | Persistent SQLite job queue, dead letter queue, process concurrency, hook auto-drain, database maintenance and DLQ recovery. |
| [validation](validation.md) | Configuration model, metadata validation, sanitizers, quality gate and error types. |
| [plex](plex.md) | Plex client, path matching, caches, health checks, performer photos, collection art and settings-window operations. |
| [worker](worker.md) | Queue processor, retry backoff, circuit breaker, outage history, recovery, rate limiting and statistics. |
| [reconciliation](reconciliation.md) | Gap detection, Plex-first discovery, runner and the auto-reconciliation scheduler. |

The entry points `Stash2Plex.py` (hooks, tasks, settings operations) and `process_queue.py` (standalone drain) are scripts and are not rendered here; see [Tasks and UI](../tasks-and-ui.md).

For design rationale read [Architecture](../../explanation/architecture.md).
