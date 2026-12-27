"""Shared functions used by `forecast.py`, `health.py` and `settle.py`"""

import sys
import time
from collections.abc import Callable
from typing import TypeVar

import psycopg

from summary import describe_error

ATTEMPTS = 3  # retry count for NESO's API and Neon's database

T = TypeVar("T")


def with_retries(
    action: Callable[[], T],  # [[params], output]
    is_transient: Callable[[Exception], bool],
    what: str,
    sleep: Callable[[float], None] = time.sleep,
    retried: list[str] | None = None,
) -> T:
    """Run `action`. If it fails with a transient error (checked by is_transient), wait 2 s then 4 s and try again.
    `what` should describe `action` for describing errors.

    `retried` keeps a record of the failures if not None."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except Exception as exc:
            if attempt == ATTEMPTS or not is_transient(exc):
                raise
            delay = 2**attempt
            failure = f"{what} failed ({describe_error(exc)})"
            print(f"{failure}; retrying in {delay} s", file=sys.stderr)
            if retried is not None:
                retried.append(failure)
            sleep(delay)
    raise AssertionError("unreachable")


def db_is_transient(exc: Exception) -> bool:
    """Connection problems, e.g. Neon still waking up, may pass on a retry."""
    return isinstance(exc, psycopg.OperationalError)  # e.g., refused connection, timeout, connection lost
