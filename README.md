# EV Charge Planner

[![CI](https://github.com/edosim/ev-charge-planner/actions/workflows/ci.yml/badge.svg)](https://github.com/edosim/ev-charge-planner/actions/workflows/ci.yml)

EV Charge Planner is a live app for planning carbon-aware charging times for electric vehicles (EVs) in the UK, based on the Carbon Intensity API (NESO) forecast of CO₂ emitted by the grid per kWh in the next 48h.


**Live demo:** [ev-charge-planner-742443010251.europe-west1.run.app](https://ev-charge-planner-742443010251.europe-west1.run.app)

<img src="docs/ev-charge-planner_frontend.png" width="600">



## What it does

- Fetches the UK's carbon intensity 48-hour forecast from the [Carbon Intensity API](https://carbonintensity.org.uk/).
- Picks the greenest half-hour slots (*discrete mode*) or the greenest continuous block of half-hour slots (*continuous mode*) before your deadline.
- Shows the picked slots, the CO₂ emissions saved compared to charging now and warns you if there isn't enough time for a full charge.

## Results

Between 01/10/2025 and 01/10/2026, EV Charge Planner would have reduced emissions by an estimated 22%, planning with finalised forecasts. Check out the analysis, including its limitations [here](analysis/README.md).

The current analysis plans with the final version of each forecast, because the Carbon Intensity API doesn't keep older ones, so the saving is likely overstated. To measure it with the forecast as it stood at plug-in time, a [forecast collector](collector/README.md) has been saving every forecast version since 15 December 2026. `analysis/realistic_savings.py` plans with the saved forecasts. Its first result will follow once there are enough nights.

## Forecast collection

A scheduled data pipeline stores the Carbon Intensity API's national forecast in PostgreSQL every 30 minutes, together with the actual values once they are published.

- **Collection:** `collector/collect.py` stores each 48-hour forecast as a snapshot (every 30 minutes), settles actual values and revised final forecasts (daily), runs a health check that fails if the data falls behind (daily), and writes a report on the week's collection (weekly).
- **Scheduling:** GitHub Actions workflows, started on time by cron-job.org through GitHub's API.
- **Database:** PostgreSQL 18 on Neon, with plain SQL migrations and least-privilege roles (see [db/README.md](db/README.md)).
- **Backups:** a weekly `pg_dump`, tested by restoring it, then published as a [GitHub release](https://github.com/edosim/ev-charge-planner/releases/tag/data-export).

Details are in [collector/README.md](collector/README.md).

## How it works

1. The browser loads a page from a single container running a FastAPI server on Google Cloud Run. The server contains the React page and the API.
2. After submitting the form, the charge needed, charger power, deadline (UK date and time) and mode are sent to the `/schedule` endpoint.
3. FastAPI checks the deadline, fetches the 48-hour forecast from the Carbon Intensity API, and drops the half-hour already in progress. It then determines the best half-hours and computes the total forecast emissions for the plan, the total forecast emissions for charging from the next half-hour and their difference.
4. The page shows a chart of the plan, the emissions, the times of the charge and warns if there are not enough slots for a full charge.


## Tech stack

| Area      | Tools                                                     |
| --------  | --------------------------------------                     |
| Backend   | Python 3.11, FastAPI, httpx, Pydantic                     |
| Frontend  | React, Vite, TypeScript, Recharts                         |
| Data      | PostgreSQL 18 (Neon), SQL, psycopg 3                      |
| Testing   | pytest, mypy, ruff, Vitest, ESLint, Postgres service containers |
| Delivery  | Docker, GitHub Actions, Google Cloud Run, cron-job.org    |

## Design decisions


- **Planning:** discrete mode picks the half-hours that give the lowest total emissions, and continuous mode finds the unbroken block with the lowest total emissions. Plans start at the next half-hour. The last slot may be partial, and is counted that way both when choosing the plan and reporting emissions.
- **Validation:** Pydantic models check every request and forecast before the planner sees them, with the same limits at the endpoint and in the request model.
- **Time:** deadlines are entered in UK time and handled in UTC, with clock changes handled explicitly.
- **Testability:** the HTTP client and the current time are injected, so tests run against a fake API with a fixed clock.
- **Deployment:** one container serves both the API and the page, on Cloud Run with no permissions and scaling to zero. Merges to main that change the app are deployed by GitHub Actions once all tests pass.
- **Data collection:** the collector reuses the app's Pydantic models, keeps each raw response next to the parsed tables, and retries never store anything twice. Its decisions are listed in [collector/README.md](collector/README.md#design-decisions).

The detailed description of each is in [docs/design-decisions.md](docs/design-decisions.md).



## Repository structure

```
ev-charge-planner/
├── backend/        # FastAPI app (api.py), planner, schemas and pytest tests
├── frontend/       # React + TypeScript page and Vitest tests
├── analysis/       # Savings analyses, SQL queries and tests
├── collector/      # Forecast collector (forecast, settle, health, report) and tests
├── db/             # SQL migrations, migration runner and tests
├── deploy/         # Artifact Registry clean-up policy
├── docs/           # App screenshot and design decisions
├── Dockerfile      # Builds the page, then the Python app
└── .github/        # CI, collection, health-check, report, export and keepalive workflows
```

## Running locally

### Backend

``` bash
cd backend
pip install -r requirements-dev.txt
uvicorn api:app --reload
```

Go to http://localhost:8000/docs to see the endpoint.

### Frontend

Start the backend first: the dev server forwards `/schedule` requests to it.

```bash
cd frontend
npm install
npm run dev
```

Go to http://localhost:5173.

### Docker

```bash
docker build -t ev-charge-planner .
docker run --rm -p 8080:8080 ev-charge-planner
```
Go to http://localhost:8080.


## Tests
### Lint and format

```bash
ruff check .
ruff format .
```

### Backend

```bash
cd backend
mypy
pytest
```

### Frontend
```bash
cd frontend
npm run lint
npm run test
```

### Collector, database and analysis

```bash
pip install -r collector/requirements-dev.txt
cd collector    # or: cd db, cd analysis
mypy
pytest
```

The database tests need a local Postgres and are skipped without one (see [collector/README.md](collector/README.md#tests)).

GitHub Actions runs these on pushes to `main` and on pull requests, with Postgres 18 service containers for the database tests, and checks that the Docker image can be built.

## Future features

- Regional forecasts.
- Price-aware charging.
- Cache the forecast API.

## Forecast data

Carbon intensity forecasts from the [Carbon Intensity API](https://carbonintensity.org.uk/) by the National Energy System Operator (NESO), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Charging plans, emissions data and the collected forecast snapshots are derived from this data.

## Licence

The code is available under the [MIT license](LICENSE).
