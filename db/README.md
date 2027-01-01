# Database

Schema, roles and migrations for the [forecast collector](../collector/README.md), on PostgreSQL 18 (Neon's free plan in production, Docker locally and in CI).

## Migrations

| File | What it does |
| --- | --- |
| `001_init.sql` | Creates `forecast_snapshot`, `forecast_value`, `settled_slot` and the `settled_latest` view, with keys, foreign keys and `CHECK` constraints |
| `002_grants.sql` | Grants each role its access, plus default privileges so future tables are readable too |
| `003_forecast_raw.sql` | Adds `forecast_raw` for raw response bodies, and a `CHECK` that a snapshot has a `first_slot` exactly when it has slots |
| `004_snapshot_trigger.sql` | Adds `triggered_by` to `forecast_snapshot`: what started each run |
| `005_export_grants.sql` | Lets `analyst` read sequences, now and in later migrations, which `pg_dump` needs for the weekly export |

`migrate.py` applies them in order, once each:

- It refuses to run unless connected as the owner role, because default privileges only cover tables created by that role.
- Each migration runs in its own transaction, together with its record in `schema_migrations`, so it is applied completely or not at all.
- It stores a SHA-256 checksum of each applied file, and stops if one has been edited since. An applied migration is never changed: a fix is a new numbered file.

## Roles

| Role | Used by | Can |
| --- | --- | --- |
| `neondb_owner` | `migrate.py` | Own and create tables and views |
| `collector` | `collect.py forecast` and `settle` | Read and insert; never update or delete |
| `analyst` | `collect.py health` and `report`, the weekly export, `realistic_savings.py`, ad-hoc queries | Read everything |
| `analysis_runner` | Saving analysis results (planned) | Read everything |

## Applying migrations

From the top-level folder, with `DATABASE_URL` set to the owner's connection string:

```bash
pip install -r db/requirements.txt
python db/migrate.py --dry-run   # list pending migrations
python db/migrate.py
```

Migrations reach Neon only from `main`, after the PR is merged, and before any code that uses them. To use an owner role with another name, set `MIGRATION_OWNER`.

## Restoring a backup

`export.yml` uploads a full `pg_dump` to the [data-export release](https://github.com/edosim/ev-charge-planner/releases/tag/data-export) every Monday. To load one into an empty local database:

```bash
createdb -h localhost -U postgres restored
pg_restore -h localhost -U postgres -d restored --no-owner --no-privileges --exit-on-error forecast-data-YYYY-MM-DD.dump
```

To replace the real database, create the four roles first, connect as the owner role, and leave out `--no-privileges` so each role gets its access back.

## Tests

```bash
cd db
pip install -r requirements-dev.txt
mypy
pytest
```

Like the collector's, the database tests need a local Postgres (`TEST_ADMIN_DATABASE_URL`, see [the collector's README](../collector/README.md#tests)) and are skipped without one. Each test creates its own database and drops it afterwards. In CI, the `db` job runs them against a Postgres 18 service container.
