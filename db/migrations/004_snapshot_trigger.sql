-- Add a trigger column to forecast_snapshot to differentiate what started the run.
-- Snapshots before this migration keep NULL, i.e., not recorded.
ALTER TABLE forecast_snapshot
    ADD COLUMN triggered_by text
    CONSTRAINT triggered_by_known
    CHECK (triggered_by IN ('manual', 'schedule', 'cron-job.org'));

