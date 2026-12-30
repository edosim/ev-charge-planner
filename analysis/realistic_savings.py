"""How much CO₂ the app would really have saved, planning with the forecast as it stood at 19:00.

savings_analysis.py plans with the final version of each forecast, which differs from what would
be present 19:00.
This script reads the forecasts saved by the collector instead (see sql/nights_as_of.sql).

Each night is planned three times: with the forecast at 19:00, with the final forecast and with the actual
values. Every plan is measured with the actual values and compared with charging from 19:00.
"""

import itertools
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

SQL_PATH = Path(__file__).resolve().parent / "sql" / "nights_as_of.sql"
NIGHTS_AS_OF = cast(LiteralString, SQL_PATH.read_text(encoding="utf-8"))


class NightAsOf(BaseModel):
    """One row of `nights_as_of.sql`; field names match the query's column names"""

    model_config = ConfigDict(frozen=True)

    night_start: datetime
    deadline: datetime
    fetched_at: datetime | None
    age: timedelta | None
    slot_start: datetime | None
    forecast: int | None
    actual: int | None
    final_forecast: int | None


class NightSlot(BaseModel):
    """One slot obtained from `nights_as_of.sql`, with its start time, forecast, final forecast and actual."""

    model_config = ConfigDict(frozen=True)

    slot_start: datetime
    forecast: int
    actual: int | None
    final_forecast: int | None


class Night(BaseModel):
    """One night, with its half-hours in `slots`. `slots` is empty when there was no usable forecast."""

    model_config = ConfigDict(frozen=True)

    night_start: datetime
    deadline: datetime
    fetched_at: datetime | None
    age: timedelta | None
    slots: list[NightSlot]


def nights_as_of(url: str, start: date, end: date) -> list[NightAsOf]:
    """Run the query for the nights from `start` to `end`. One `NightAsOf` per row."""
    with psycopg.connect(url) as conn, conn.cursor(row_factory=class_row(NightAsOf)) as cur:
        return cur.execute(NIGHTS_AS_OF, {"start": start, "end": end}).fetchall()


def group_nights(rows: list[NightAsOf]) -> list[Night]:
    """Groups output of `nights_as_of.sql` by night and returns a list of `Night` objects.

    Rows are expected to be ordered by `night_start` and `slot_start`."""
    nights: list[Night] = []

    for _, group in itertools.groupby(rows, key=lambda r: r.night_start):
        night_rows = list(group)
        first = night_rows[0]

        slots = [
            NightSlot(slot_start=r.slot_start, forecast=r.forecast, actual=r.actual, final_forecast=r.final_forecast)
            for r in night_rows
            if r.slot_start is not None and r.forecast is not None
        ]
        nights.append(
            Night(
                night_start=first.night_start,
                deadline=first.deadline,
                fetched_at=first.fetched_at,
                age=first.age,
                slots=slots,
            )
        )
    return nights
