"""Tests for collect.py's entry point, `main`: the settings it checks before running a command.

None of these need a database: they use no connection string, or an unusable one.
"""

import pytest

import collect
import forecast


def test_missing_database_url_exits_with_2(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main(["forecast"]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_settle_command_needs_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main(["settle"]) == 2


def test_health_command_needs_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main(["health"]) == 2


@pytest.mark.parametrize("triggered_by", ["cron", "Manual", ""])
def test_unknown_trigger_exits_with_2_before_fetching(monkeypatch, capsys, triggered_by):
    monkeypatch.setenv("DATABASE_URL", "host=invalid.invalid")
    monkeypatch.setenv("TRIGGER", triggered_by)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("The API was called")

    monkeypatch.setattr(forecast, "fetch_body", fail_if_called)
    assert collect.main(["forecast"]) == 2
    assert "TRIGGER" in capsys.readouterr().err
