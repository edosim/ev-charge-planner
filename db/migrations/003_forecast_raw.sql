-- Keep each API response exactly as received, next to the parsed tables.
CREATE TABLE forecast_raw (
    snapshot_id  bigint PRIMARY KEY REFERENCES forecast_snapshot ON DELETE CASCADE,
    body         jsonb  NOT NULL
);

-- A response that fails validation is still kept: its snapshot has no slots
-- (slot_count = 0) and so no first_slot, and its body goes into forecast_raw.
ALTER TABLE forecast_snapshot ALTER COLUMN first_slot DROP NOT NULL;
ALTER TABLE forecast_snapshot
    ADD CONSTRAINT first_slot_only_with_slots
    CHECK ((slot_count = 0) = (first_slot IS NULL));

GRANT SELECT, INSERT ON forecast_raw TO collector;
-- SELECT for analyst and analysis_runner comes from the default privileges in 002.
