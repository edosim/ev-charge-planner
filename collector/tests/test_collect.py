"""Tests for collect.py's entry point, `main`: the settings it checks before running a command.

None of these need a database: they use no connection string, or an unusable one.
"""

import psycopg
import pytest

import collect
import forecast


@pytest.mark.parametrize("command", ["forecast", "settle", "health", "report"])
def test_missing_database_url_exits_with_2(monkeypatch, capsys, command):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert collect.main([command]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


@pytest.mark.parametrize("triggered_by", ["cron", "Manual", ""])
def test_unknown_trigger_exits_with_2_before_fetching(monkeypatch, capsys, triggered_by):
    monkeypatch.setenv("DATABASE_URL", "host=invalid.invalid")
    monkeypatch.setenv("TRIGGER", triggered_by)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("The API was called")

    monkeypatch.setattr(forecast, "fetch_body", fail_if_called)
    assert collect.main(["forecast"]) == 2
    assert "TRIGGER" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["health", "report"])
def test_operational_error_does_not_expose_host(monkeypatch, capsys, command):
    monkeypatch.setenv("DATABASE_URL", "host=invalid.invalid")

    def fail_with_operational_error(*args, **kwargs):
        raise psycopg.OperationalError("failed to resolve host 'db-host.invalid'")

    monkeypatch.setattr(collect, command, fail_with_operational_error)

    assert collect.main([command]) == 1
    err = capsys.readouterr().err
    assert "db-host.invalid" not in err
    assert err == "Could not use the database (OperationalError).\n"
