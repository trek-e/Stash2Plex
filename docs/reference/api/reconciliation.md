# reconciliation module

Gap detection, Plex-first discovery, runner and the auto-reconciliation scheduler.

See also: [Reconcile and Recover](../../how-to/reconcile-and-recover.md).

Scopes: `all`, `recent`, `recent_7days`, `missing_metadata`. They are triggered by the `reconcile_*` task modes (see [Tasks and UI](../tasks-and-ui.md)).

## GapDetectionEngine

::: reconciliation.engine
    options:
      members_order: source
      show_source: true

## GapDetector

::: reconciliation.detector
    options:
      members_order: source
      show_source: true

## Plex-first discovery

::: reconciliation.plex_first
    options:
      members_order: source
      show_source: true

## Runner

::: reconciliation.runner
    options:
      members_order: source
      show_source: true

## Scheduler

::: reconciliation.scheduler
    options:
      members_order: source
      show_source: true

