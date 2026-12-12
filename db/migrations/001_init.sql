CREATE TABLE forecast_snapshot (
    snapshot_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fetched_at   timestamptz NOT NULL,          -- when the request was sent
    runner       text        NOT NULL,          -- 'github-actions' | 'manual'
    slot_count   smallint    NOT NULL,
    first_slot   timestamptz NOT NULL,
    UNIQUE (runner, fetched_at)                 -- a retry within one run can't insert twice
);
CREATE INDEX ON forecast_snapshot (fetched_at);
 
CREATE TABLE forecast_value (
    snapshot_id  bigint      NOT NULL REFERENCES forecast_snapshot ON DELETE CASCADE,
    slot_start   timestamptz NOT NULL,
    forecast     smallint    NOT NULL CHECK (forecast >= 0),
    PRIMARY KEY (snapshot_id, slot_start),
    CHECK (date_bin('30 minutes', slot_start, timestamptz '2000-01-01Z') = slot_start)
);
CREATE INDEX ON forecast_value (slot_start);
 
-- Actuals and final forecasts, append-only: a new row only when a value changes,
-- so revisions are kept rather than overwritten.
CREATE TABLE settled_slot (
    slot_start      timestamptz NOT NULL,
    fetched_at      timestamptz NOT NULL,
    actual          smallint    NOT NULL CHECK (actual >= 0),
    final_forecast  smallint    CHECK (final_forecast >= 0),
    PRIMARY KEY (slot_start, fetched_at)
);
 
-- Latest version of each settled slot. It lives here, not with the analysis views,
-- because the settle job (week 1) inserts through it.
CREATE VIEW settled_latest AS
SELECT DISTINCT ON (slot_start) slot_start, actual, final_forecast
FROM settled_slot
ORDER BY slot_start, fetched_at DESC;
