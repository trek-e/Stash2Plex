# sync_queue module

Persistent SQLite job queue, dead letter queue, process concurrency, hook auto-drain, database maintenance and DLQ recovery.

See also: [Architecture](../../explanation/architecture.md).

`get_queued_scene_ids(queue_path, completed_window=604800.0)` skips scenes queued or completed within the last 7 days. `recover_outage_jobs` calls it with `completed_window=0` so only pending/in-progress rows block recovery. See [Matching and Sync Lifecycle](../../explanation/matching-and-sync-lifecycle.md).

## QueueManager

::: sync_queue.manager
    options:
      members_order: source
      show_source: true

## Operations

::: sync_queue.operations
    options:
      members_order: source
      show_source: true

## Dead Letter Queue

::: sync_queue.dlq
    options:
      members_order: source
      show_source: true

## DLQ recovery

::: sync_queue.dlq_recovery
    options:
      members_order: source
      show_source: true

## Database maintenance

::: sync_queue.maintenance
    options:
      members_order: source
      show_source: true

## Process guard

::: sync_queue.process_guard
    options:
      members_order: source
      show_source: true

## Drain trigger

::: sync_queue.drain_trigger
    options:
      members_order: source
      show_source: true

