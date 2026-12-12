GRANT SELECT, INSERT ON forecast_snapshot, forecast_value, settled_slot TO collector;
GRANT SELECT ON settled_latest TO collector;    -- used by the settle insert

GRANT SELECT ON ALL TABLES IN SCHEMA public TO analyst, analysis_runner;
-- GRANT ... ON ALL TABLES only covers objects that already exist. This line covers
-- tables and views that later migrations create. It applies only to objects created
-- by the role that runs it, so always run migrations as the owner role.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO analyst, analysis_runner;