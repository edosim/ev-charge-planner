-- pg_dump also reads the counter behind `snapshot_id`
-- 002 only covers the tables
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO analyst;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO analyst;
