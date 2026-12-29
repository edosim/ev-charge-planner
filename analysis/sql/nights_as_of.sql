-- For each night, the forecast as it stood at 19:00 UK time, with the actual values
-- and the final forecast. One row per half-hour from 19:00 to 07:00.
-- The forecast comes from the last snapshot before 19:00, if it is less than an hour old.
-- A night without a usable forecast still gets one row, with no half-hour or values.
-- Parameters: start and end, the dates of the first and last night.
WITH nights AS (
    SELECT
        ts AT TIME ZONE 'Europe/London' AS night_start,
        -- add the 12 hours in local time, so the night ends at 07 am when the clocks change too
        (ts + INTERVAL '12 hours') AT TIME ZONE 'Europe/London' AS deadline
    FROM generate_series(
        %(start)s::date + TIME '19:00',
        %(end)s::date + TIME '19:00',
        INTERVAL '1 day'
    ) AS ts
),
start_of_night AS (
  SELECT
      c.snapshot_id,
      n.night_start,
      n.deadline,
      c.fetched_at,
      n.night_start - c.fetched_at AS age
  FROM nights n
  LEFT JOIN LATERAL (
    SELECT f.snapshot_id, f.fetched_at
    FROM forecast_snapshot f
    WHERE f.fetched_at < n.night_start
    ORDER BY f.fetched_at DESC
    LIMIT 1
  ) c ON TRUE
)
SELECT n.night_start,
       n.deadline,
       n.fetched_at,
       n.age,
       v.slot_start,
       v.forecast,
       s.actual,
       s.final_forecast
FROM start_of_night n
LEFT JOIN forecast_value v
  ON v.snapshot_id = n.snapshot_id
  AND v.slot_start >= n.night_start
  AND v.slot_start < n.deadline
  AND n.age < INTERVAL '1 hour'  -- an older snapshot isn't used, but its night still gets a row
LEFT JOIN settled_latest s USING (slot_start)
ORDER BY night_start, slot_start;
