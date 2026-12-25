"""Collect Carbon Intensity forecasts into Postgres.

Commands:
    forecast   save the current 48-hour national forecast as one snapshot
    settle     save actual values and final forecasts for the last 7 days
    health     check that collection is on track; exit 1 if it isn't
    report     summarise last week's collection, the actuals of the week before, and storage

Environment:
    DATABASE_URL   connection string for the `collector` role (`analyst` for `health` and `report`)
    RUNNER_NAME    who is running this, e.g. 'github-actions' (`forecast` only, default: 'manual')
    TRIGGER        what event triggered this run, e.g. 'cron-job.org' (`forecast` only, default: 'manual')

Usage (PowerShell):
    $env:DATABASE_URL = "<collector connection string>"
    python collector/collect.py forecast
    python collector/collect.py settle
    python collector/collect.py health
    python collector/collect.py report
"""

import argparse
import os
import sys
from pathlib import Path

import psycopg

# Reuse the app's API address and models
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from forecast import collect_forecast, TRIGGERED_BY_VALUES
from health import health
from report import report
from settle import settle
from summary import describe_error


def main(argv: list[str] | None = None) -> int:
    try:
        return run_command(argv)
    except psycopg.OperationalError as exc:
        # Its message can name the database host, and the run's log is public.
        print(f"Could not use the database ({describe_error(exc)}).", file=sys.stderr)
        return 1


def run_command(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("forecast", help="save the current 48-hour forecast as one snapshot")
    commands.add_parser("settle", help="save actual values and final forecasts for the last 7 days")
    commands.add_parser("health", help="check that collection is on track; exit 1 if it isn't")
    commands.add_parser("report", help="summarise the last full week: collection, actuals and storage")
    args = parser.parse_args(argv)

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("Set DATABASE_URL to the database connection string.", file=sys.stderr)
        return 2

    if args.command == "forecast":
        runner = os.environ.get("RUNNER_NAME", "manual")
        triggered_by = os.environ.get("TRIGGER", "manual")
        if triggered_by not in TRIGGERED_BY_VALUES:
            print(f"Unknown TRIGGER value. Got {triggered_by!r},"
                  f" expected one of {', '.join(TRIGGERED_BY_VALUES)}",
                  file=sys.stderr)
            return 2
        return collect_forecast(database_url, runner=runner, triggered_by=triggered_by)
    if args.command == "settle":
        return settle(database_url)
    if args.command == "health":
        return health(database_url)
    if args.command == "report":
        return report(database_url)
    raise AssertionError(f"Unknown command {args.command!r}")


if __name__ == "__main__":
    sys.exit(main())
