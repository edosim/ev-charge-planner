# Carbon savings analysis: how much CO₂ would EV Charge Planner have saved?

Between 01/10/2025 and 01/10/2026, scheduling a 28 kWh charge at 7 kW between 19:00 and 07:00 (UK time) would have cut emissions by 22% in both modes, planning with finalised forecasts: ~0.9 kg CO₂ per charge, or ~320 kg over the year.

## Question

How much CO₂ does scheduling an overnight charge save, compared with charging as soon as the EV is plugged in?


## Data

- **Source:** [Carbon Intensity API](https://carbonintensity.org.uk/), national endpoint `/intensity/{from}/{to}`
- **Period:** 01/10/2025 to 01/10/2026 (365 days, half-hourly)
- **Fields used:** `forecast` (to plan charge) and `actual` (to measure emissions)
- **Licence:** data by the National Energy System Operator (NESO), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)


## The set-up

This analysis simulates an EV that is plugged in every night at 19:00 and must be charged by 07:00 the next morning (UK time). The EV needs 28 kWh every night and power is delivered constantly at 7 kW. This takes exactly 4 hours (or 8 half-hour slots).

Three scenarios were compared:

- Charge immediately: start at 19:00 and charge during the first 8 slots.
- Discrete mode: charge during the 8 greenest slots.
- Continuous mode: charge during the greenest 8-slot block.

The plans were made with the app's `plan_charge` function using the forecast intensity. The emissions for every plan were then calculated with the actual intensity.

## Results




| Mode        | Average emissions per charge (kg) | Average saving per charge (kg) |
| ----------- | -----------                       | ----------                     |
| Charge now  | 3.99                              |                                |
| Discrete    | 3.12                              | 0.87 (22%)                     |
| Continuous  | 3.10                              | 0.89 (22%)                     |


Smart charging cut emissions by slightly less than a quarter.

Surprisingly, continuous charging saved slightly more than discrete charging by 20 gCO₂ per charge. This is due to the difference between the forecast and the actual carbon intensity, as well as the fact that usually the least carbon intense half-hours are clustered at night when the energy demand decreases.

## Limitations

- **Average and marginal emissions:** the Carbon Intensity API reports the predicted average carbon intensity of the grid. However, a more relevant quantity would be the marginal carbon intensity which describes where extra energy to match demand would come from.
- **Historical forecasts are final values:** the API does not keep forecast history. As each slot's forecast is updated, the earlier version is overwritten ([source](https://github.com/nmpowell/carbon-intensity-forecast-tracking)). The historical forecast is thus the latest version and likely more accurate than the one available at 19:00. The [forecast collector](../collector/README.md) now saves each version, and `realistic_savings.py` uses them to measure this.
- **National carbon intensity:** the study uses the national average, but local intensity varies.
- **Forecast error:** plans use forecasts, so some savings are lost when forecasts are wrong (actual emissions were 9% and 14% higher for the continuous and discrete modes, respectively).
- **Simplified charging:** constant power across all slots, no battery losses, same plug-in time every day. Nights with a missing forecast or actual value are skipped and listed when the script runs (the tested period had no skipped nights).

## Reproduce

To reproduce these results, `savings_analysis.py` only needs the backend packages. From the top-level folder:


```bash
pip install -r backend/requirements.txt
python analysis/savings_analysis.py
```

The script imports the planner from `backend/planner.py`, so it measures the same code the app runs. It downloads the data from the Carbon Intensity API, so it needs an internet connection.

The tests use the collector's packages, and the database tests also need a local Postgres (see [`collector/README.md`](../collector/README.md)): `pip install -r collector/requirements-dev.txt`, then `cd analysis && mypy && pytest`.

### With the forecast at 19:00

`realistic_savings.py` plans with the forecasts saved by the [collector](../collector/README.md), so it needs its database. To use the published data, [restore a backup](../db/README.md#restoring-a-backup) into a local Postgres. From the top-level folder:

```bash
pip install -r collector/requirements.txt
python analysis/realistic_savings.py
```

Set `DATABASE_URL` to the database's connection string first. The script only reads, so the `analyst` role is enough. For a restored backup, connect as the user you restored it with. The first and last night are set at the bottom of the file. Nights that ended less than 8 days ago are left out, because their actual values can still change.

## Files

- `savings_analysis.py` downloads the data and runs the analysis.
- `tests/test_analysis.py` tests the date chunking, the missing-data helper, and skipping incomplete nights.
- `sql/nights_as_of.sql` returns, for each night, the forecast as it stood at 19:00, with the actual values. It reads the collector's database, and its tests are in `tests/test_nights_as_of.py`.
- `sql/planner.sql` plans the same nights in SQL, in both modes, to check the Python planner. Its tests are in `tests/test_sql_planner.py`.
- `realistic_savings.py` reads the saved forecasts and compares planning with the forecast at 19:00, the final forecast and the actual values.
- `tests/test_realistic_savings.py` tests grouping and skipping nights, the emissions of each plan, and the printed results.
