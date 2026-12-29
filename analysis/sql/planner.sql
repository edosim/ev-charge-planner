-- For each night, the 8 half-hours to charge in (28 kWh at 7 kW), planned with the forecast as it stood
-- at 19:00 UK time, in both modes. One row per chosen half-hour: 16 per night, 8 per mode.
-- It exists to check the app's Python planner: both must choose the same half-hours.
-- Nights without a complete forecast from 19:00 to 07:00 are left out.
-- The CTEs up to nights_as_of are a copy of nights_as_of.sql, and a test checks they match.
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
),
nights_as_of AS (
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
),
counted_nights AS (
  SELECT n.*,
         COUNT(*) OVER (PARTITION BY n.night_start) AS half_hours
  FROM nights_as_of n
),
complete_nights AS (
  SELECT *
  FROM counted_nights
  WHERE half_hours * INTERVAL '30 minutes' = deadline - night_start
),
forward_windowed AS(
  SELECT night_start,
    slot_start,
    SUM(forecast) OVER w AS moving_sum_8_rows,
    COUNT(*) OVER w AS row_count
  FROM complete_nights
  WINDOW w AS (
      PARTITION BY night_start
      ORDER BY slot_start
      ROWS BETWEEN CURRENT ROW AND 7 FOLLOWING
  )
),
best_slot_starts AS (
  SELECT DISTINCT ON (night_start)
    night_start,
    slot_start,
    moving_sum_8_rows
  FROM forward_windowed
  WHERE row_count = 8
  ORDER BY night_start, moving_sum_8_rows, slot_start
),
continuous_mode AS (
  SELECT
    n.night_start,
    n.deadline,
    n.fetched_at,
    n.age,
    n.slot_start,
    n.forecast,
    n.actual,
    n.final_forecast,
    'continuous' AS mode
  FROM complete_nights n
  JOIN best_slot_starts b USING (night_start)
  WHERE n.slot_start BETWEEN b.slot_start AND b.slot_start + INTERVAL '3 hours 30 minutes' -- both ends included: 8 half-hours
),
ranked_nights AS (
  SELECT
    n.*,
    ROW_NUMBER() OVER (
      PARTITION BY n.night_start
      ORDER BY n.forecast, n.slot_start
    ) AS row_num
  FROM complete_nights n
),
discrete_mode AS (
  SELECT
    night_start,
    deadline,
    fetched_at,
    age,
    slot_start,
    forecast,
    actual,
    final_forecast,
    'discrete' AS mode
  FROM ranked_nights
  WHERE row_num <= 8 --slots, i.e., 28 kWh / 7 kW * 2
)

SELECT * FROM continuous_mode
UNION ALL
SELECT * FROM discrete_mode
ORDER BY night_start, mode, slot_start
