"""Database fixtures for the collector tests. It also loads fixtures from db/tests/db_fixtures.py

Like db/tests, these need a LOCAL Postgres and are skipped unless
TEST_ADMIN_DATABASE_URL is set.

    $env:TEST_ADMIN_DATABASE_URL = "postgresql://postgres:localdev@localhost:5432/postgres"

Each test that uses them gets its own brand-new database, which is dropped afterwards.
"""


import pytest


pytest_plugins = ["db_fixtures"]


@pytest.fixture(autouse=True)
def no_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI sets GITHUB_STEP_SUMMARY; without this, tests would write to CI's own run page."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
