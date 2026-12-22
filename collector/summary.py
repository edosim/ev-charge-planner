"""Run summaries with shared formatting written as Markdown to the GitHub Actions page"""

import os
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import httpx

HALF_HOUR = timedelta(minutes=30)
MAX_RANGES_SHOWN = 10  # the rest go in a collapsed <details> block

class TimeRange(NamedTuple):
    """From the start of the first half-hour to the end of the last.
    Used in formatting of time ranges."""
    start: datetime
    end: datetime


def fmt_duration(td: timedelta | None) -> str:
    """Format a duration, e.g., '2 h 58 min' or '31 min'."""
    if td is None:
        return "none"
    minutes = round(td.total_seconds() / 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def fmt_moment(dt: datetime) -> str:
    """Format a moment in time, e.g., 'Fri 18 Dec 2026, 20:05 UTC'."""
    return f"{dt.astimezone(timezone.utc).strftime('%a %d %b %Y, %H:%M')} UTC"


def fmt_halfhour(dt: datetime) -> str:
    """Format the start or end of a half-hour slot, e.g., '18 Dec 20:00'."""
    return dt.astimezone(timezone.utc).strftime('%d %b %H:%M')


def fmt_range(r: TimeRange) -> str:
    """Formats time range of continuous half hours from start of first to end of last,
    e.g., '18 Dec 20:00 to 19 Dec 00:30 (9 half-hours)'."""
    count = (r.end - r.start) // HALF_HOUR
    unit = "half-hour" if count == 1 else "half-hours"
    return f"{fmt_halfhour(r.start)} to {fmt_halfhour(r.end)} ({count} {unit})"


def group_halfhours(starts: Iterable[datetime]) -> list[TimeRange]:
    """Group half hours in continuous `TimeRange`s."""
    ranges: list[TimeRange] = []
    for start in sorted(starts):
        if ranges and start == ranges[-1].end:
            ranges[-1] = TimeRange(ranges[-1].start, start + HALF_HOUR)
        else:
            ranges.append(TimeRange(start, start + HALF_HOUR))
    return ranges


def start_of_halfhour(dt: datetime) -> datetime:
    """The start of the half-hour that `dt` falls in, e.g. 22:37:15 gives 22:30:00."""
    return dt.replace(minute=dt.minute // 30 * 30, second=0, microsecond=0)


def ranges_as_markdown(ranges: list[TimeRange]) -> str:
    """A bullet list of ranges; those after the first MAX_RANGES_SHOWN are collapsed."""
    bullets = [f"- {fmt_range(r)}" for r in ranges]
    shown, hidden = bullets[:MAX_RANGES_SHOWN], bullets[MAX_RANGES_SHOWN:]
    if hidden:
        # GitHub only renders Markdown inside <details> after a blank line.
        shown += ["", f"<details><summary>{len(hidden)} more</summary>", "", *hidden, "", "</details>"]
    return "\n".join(shown)


def write_summary(markdown: str) -> None:
    """Add `markdown` to the run page. Does nothing outside GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(markdown + "\n")


def describe_error(exc: Exception) -> str:
    """What went wrong, safe for a public page: never the message, which can name the database host."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def retry_note(retried: list[str]) -> str:
    """A paragraph listing the retried failures, for the end of a summary. Empty if nothing was retried."""
    if not retried:
        return ""
    times = "once" if len(retried) == 1 else f"{len(retried)} times"
    return f"\n\nRetried {times}: {'; '.join(retried)}."


@contextmanager
def failure_summary(title: str, run: str, what: str) -> Generator[None]:
    """If the `with` block raises, say so on the run page, then let the error carry on."""
    try:
        yield
    except Exception as exc:
        write_summary(f"## ❌ {title}\n\n{run}\n\n{what} failed: {describe_error(exc)}. See the log for details.")
        raise
