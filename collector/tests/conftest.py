"""Fixtures for the collector tests. The database ones are loaded from db/tests/db_fixtures.py."""

import pytest

pytest_plugins = ["db_fixtures"]


@pytest.fixture(autouse=True)
def no_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI sets GITHUB_STEP_SUMMARY; without this, tests would write to CI's own run page."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
