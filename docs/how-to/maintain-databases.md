# How to maintain the databases

Stash2Plex keeps a queue, a dead letter queue and caches in its data directory (see [Data and environment](../reference/data-and-environment.md)).

## Run maintenance now

Run the **Database Maintenance** task from the plugin's tasks. It prunes old completed and failed queue rows and old DLQ entries, trims caches and compacts the databases. It skips if another Stash2Plex process is busy. Retry later.

## Change the automatic schedule

Maintenance runs automatically after a **Process Queue** drain, every `db_maintenance_interval_days` days. The default is `7`.

1. Open the **Advanced** tab of the **Settings** window.
2. Set **db_maintenance_interval_days** (0 to 365).
3. **Save**.

Set `0` to run it only by hand.

## Check queue size

Run **View Queue Status**. Pending and DLQ counts appear in **Settings > Logs** (filter `[Stash2Plex]`).

## Control DLQ retention

`dlq_retention_days` sets how long failed jobs are kept (default 30). **Purge Old DLQ Entries** applies the 30-day rule immediately. **Clear Dead Letter Queue** removes everything.

## Reset everything

1. Run **Clear Pending Queue** and **Clear Dead Letter Queue**.
2. Run **Clear Match Cache**.
3. Run **Database Maintenance**.

Setting reference: [Configuration](../reference/configuration.md).
