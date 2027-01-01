# Forecast collector

Saves every version of the Carbon Intensity API's national forecast into Postgres, so the savings analysis can plan with the forecast a driver would really have seen when plugging in.

## Why

The API doesn't keep old forecasts. Each update overwrites the previous one, so the "historical forecast" is the last version issued for each half-hour. The [savings analysis](../analysis/README.md) plans with that version, which makes its result optimistic.

The collector stores each forecast as it is published. Collection started on 15 December 2026.

## What it does

`collect.py` has four commands, each run by its own GitHub Actions workflow:

| Command | When (UTC) | What it does | Database role |
| --- | --- | --- | --- |
| `forecast` | Every 30 min, at :22 and :52 | Fetches the 48-hour forecast (`/intensity/{now}/fw48h`) and stores it as one snapshot | `collector` |
| `settle` | Daily at 03:17 | Fetches the last 7 days (`/intensity/{from}/{to}`) and stores actual values and final forecasts that are new or revised | `collector` |
| `health` | Daily at 04:47 | Checks that snapshots and actuals are up to date, and fails if they aren't | `analyst` (read-only) |
| `report` | Mondays at 05:17 | Summarises the last full week: snapshots, the actuals of the week before, and storage | `analyst` (read-only) |

`forecast` runs at :22 and :52 because NESO's updates arrive between about 7 and 22 minutes after each half-hour starts.

A fifth workflow, `export.yml`, runs on Mondays at 05:47. It makes a full `pg_dump` as `analyst`, checks that it restores, and uploads it to the [data-export release](https://github.com/edosim/ev-charge-planner/releases/tag/data-export). [`db/README.md`](../db/README.md#restoring-a-backup) explains how to restore one.

A sixth workflow, `keepalive.yml`, runs on Mondays at 06:27 and re-enables all six, because GitHub switches off workflows that have a `schedule` after 60 days without repository activity.

Every run writes a summary to its page on GitHub.

## How it works


1. **Triggering.** cron-job.org calls GitHub's API to start each workflow on time. `health` and `keepalive` also keep GitHub's own `schedule` as a backup, so a check still runs if cron-job.org stops. The other workflows don't use it, because it isn't reliable. In the first two weeks, it started between 2 and 5 of the 48 daily `forecast` runs, at random times.
2. **`forecast`.** The response is fetched as raw JSON, with up to 3 attempts on network errors, 429 and 5xx. It is then validated with the app's own `ForecastResponse` model, so the data passes the same checks as in the live app. One transaction stores the snapshot, the raw body and one row per half-hour. The raw body is stored even if the response fails validation.
3. **`settle`.** The response may have gaps, which are reported as missing, but repeated or overlapping half-hours are rejected. One statement (a data-modifying CTE) turns the slots into rows with `unnest`, labels each one new, revised or unchanged against the latest stored version, and inserts only the new and revised ones. Revisions are added as new rows, never overwritten.
4. **`health`.** One SQL query, built from CTEs, a `lag` window function, `FILTER` and a `generate_series` anti-join, checks how up to date the data is. The run fails if, in the last 24 hours, there are fewer than 44 of 48 snapshots, a gap over 75 minutes or an unusable response; if the latest snapshot is over 75 minutes old or reaches less than 42 hours ahead; or if the newest actual is over 30 hours old.
5. **`report`.** Three SQL queries summarise the week per day or per table: snapshots, gaps and incomplete forecasts; actuals and how much they were revised; and the rows and storage added. Actuals are reported a week later than snapshots, once `settle` has finished with them. The report only informs, so missing data never fails it.
6. **`export.yml`.** The dump is restored into an empty Postgres 18, and each table must have at least as many rows as the database had just before. Only then is it uploaded, so every file in the release has been restored once.

## Data

| Table | One row per | Holds |
| --- | --- | --- |
| `forecast_snapshot` | API call | When it was fetched, by which runner, what triggered it, how many slots |
| `forecast_value` | Half-hour per snapshot | The forecast for that half-hour (~96 rows per snapshot, ~1.7 M a year) |
| `forecast_raw` | Snapshot | The response body exactly as received (`jsonb`) |
| `settled_slot` | Half-hour per version | Actual intensity and final forecast; a new row only when a value changes |
| `settled_latest` (view) | Half-hour | The latest version of each settled half-hour |

The schema, migrations and roles are described in [`db/README.md`](../db/README.md).

## Design decisions

- **Same validation as the app.** Forecast responses go through the backend's Pydantic models. A response they reject is kept only in `forecast_raw`, and the run fails, so nothing is lost and nothing unusual is handled silently.
- **Raw and clean layers.** The raw body keeps fields that aren't modelled yet, so the clean tables can be rebuilt.
- **Missing forecasts.** The collector stores every half-hour that has a forecast, so a missing row means "no forecast". The app stops at the first gap, and the analysis skips a night with any half-hour missing.
- **Idempotency.** `UNIQUE (runner, fetched_at)` with `ON CONFLICT DO NOTHING` stops a retry from storing a snapshot twice. `IS DISTINCT FROM` makes a repeated `settle` add nothing.
- **Least privilege.** `collector` can only read and insert. `health`, `report` and the export connect as the read-only `analyst`. The collection workflows' GitHub tokens can only read the code, and keepalive's can only re-enable workflows. The export's can write to the repository, which uploading to a release needs, so that workflow doesn't check out or run any of the repository's code. The cron-job.org token can only manage workflow runs on this repository.
- **UTC everywhere.** Times are stored as `timestamptz` and converted to UK time only in queries.

## Running locally

The commands need a Postgres with the migrations applied (see [`db/README.md`](../db/README.md)). From the top-level folder:

```bash
pip install -r collector/requirements.txt
python collector/collect.py forecast
python collector/collect.py settle
python collector/collect.py health
python collector/collect.py report
```

Set `DATABASE_URL` to the `collector` role's connection string first (`analyst` for `health` and `report`). For a real database, enter it in a way that doesn't save it to your shell history (in PowerShell, `$env:DATABASE_URL = Read-Host`). Local runs are labelled `runner = 'manual'`.

## Tests

```bash
cd collector
pip install -r requirements-dev.txt
mypy
pytest
```

The API is faked with `httpx.MockTransport`, and the clock and `sleep` are injected. Database tests need a **local** Postgres and are skipped unless `TEST_ADMIN_DATABASE_URL` is set. Each test gets a fresh database with the migrations applied, and any host other than `localhost` is refused, so the tests can never touch Neon:

```bash
docker run --name ev-pg -e POSTGRES_PASSWORD=localdev -p 5432:5432 -d postgres:18
export TEST_ADMIN_DATABASE_URL=postgresql://postgres:localdev@localhost:5432/postgres
pytest
```

In CI, the `collector` job runs the same tests against a Postgres 18 service container.

## Files

- `collect.py`: the entry point, which reads the settings and runs a command.
- `forecast.py`, `settle.py`, `health.py`, `report.py`: one module per command.
- `neso.py`: requests to the Carbon Intensity API.
- `common.py`, `summary.py`: retries, and the formatting of run summaries.
- `tests/`: one test file per module, with shared helpers in `helpers.py`. `conftest.py` loads the database fixtures from `db/tests/db_fixtures.py`, which the `db` and `analysis` tests use too.
- `../.github/workflows/collect.yml`, `settle.yml`, `health.yml`, `report.yml`, `export.yml`, `keepalive.yml`: the scheduled workflows.

## Data licence

Forecast data from the [Carbon Intensity API](https://carbonintensity.org.uk/) by the National Energy System Operator (NESO), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
