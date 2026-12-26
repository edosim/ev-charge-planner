"""Tests for db/migrate.py.

The tests that need Postgres use your local Docker database and are skipped
unless TEST_ADMIN_DATABASE_URL is set to a superuser connection string, e.g.

    $env:TEST_ADMIN_DATABASE_URL = "postgresql://postgres:localdev@localhost:5432/postgres"

Each of those tests gets its own brand-new database, which is dropped afterwards.
"""

import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import migrate

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL")
ROLE_PASSWORD = os.environ.get("TEST_ROLE_PASSWORD", "localdev")
ROLES = ("neondb_owner", "collector", "analyst", "analysis_runner")
REAL_MIGRATIONS = migrate.MIGRATIONS_DIR  # saved before any test swaps it out


# ---- helpers ----

def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def query(url: str, text: LiteralString, params: tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
    with psycopg.connect(url) as conn:
        return conn.execute(text, params).fetchall()


# ---- fixtures ----

@pytest.fixture(scope="session")
def admin_url() -> str:
    """Superuser connection to a LOCAL Postgres, or skip the test."""
    if ADMIN_URL is None:
        pytest.skip("TEST_ADMIN_DATABASE_URL not set")
    host = conninfo_to_dict(ADMIN_URL).get("host")
    if host not in ("localhost", "127.0.0.1"):
        pytest.fail(f"Refusing to run database tests on {host!r}: local databases only.")
    return ADMIN_URL


@pytest.fixture(scope="session")
def roles(admin_url: str) -> None:
    """Create the four roles if they're missing, as on Neon.

    Your Docker database already has them; a CI database starts with none.
    """
    with psycopg.connect(admin_url, autocommit=True) as admin:
        for role in ROLES:
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                continue
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(ROLE_PASSWORD)
                )
            )


@pytest.fixture
def db_url(admin_url: str, roles: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A brand-new, empty database owned by neondb_owner, with DATABASE_URL pointing at it."""
    name = f"migrate_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER neondb_owner").format(sql.Identifier(name)))

    url = make_conninfo(admin_url, dbname=name, user="neondb_owner", password=ROLE_PASSWORD)
    monkeypatch.setenv("DATABASE_URL", url)
    yield url

    # Runs after the test, even if it failed.
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def migrations_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point migrate.py at an empty temporary folder instead of db/migrations."""
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    return tmp_path


# ---- checksum (no database) ----

def test_checksum_same_for_windows_and_linux_line_endings(tmp_path: Path):
    lf = tmp_path / "lf.sql"
    crlf = tmp_path / "crlf.sql"
    lf.write_bytes(b"SELECT 1;\nSELECT 2;\n")
    crlf.write_bytes(b"SELECT 1;\r\nSELECT 2;\r\n")
    assert migrate.checksum(lf) == migrate.checksum(crlf)


def test_checksum_changes_when_text_changes(tmp_path: Path):
    f = write(tmp_path / "a.sql", "SELECT 1;\n")
    before = migrate.checksum(f)
    write(f, "SELECT 2;\n")
    assert migrate.checksum(f) != before


# ---- main (no database) ----

def test_missing_database_url_exits_with_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert migrate.main([]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


# ---- main (database) ----

def test_applies_real_migrations_once(db_url: str, capsys: pytest.CaptureFixture[str]):
    assert migrate.main([]) == 0
    expected = [(f.stem,) for f in sorted(REAL_MIGRATIONS.glob("*.sql"))]
    assert query(db_url, "SELECT version FROM schema_migrations ORDER BY version") == expected

    capsys.readouterr()  # throw away the first run's output

    assert migrate.main([]) == 0
    assert "up to date" in capsys.readouterr().out


def test_dry_run_applies_nothing(db_url: str, capsys: pytest.CaptureFixture[str]):
    assert migrate.main(["--dry-run"]) == 0
    assert "Would apply 001_init.sql" in capsys.readouterr().out
    assert query(db_url, "SELECT to_regclass('forecast_snapshot')") == [(None,)]
    # Known side effect: the tracking table is created, but stays empty.
    assert query(db_url, "SELECT count(*) FROM schema_migrations") == [(0,)]


def test_refuses_to_run_as_another_role(db_url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(migrate, "OWNER_ROLE", "someone_else")
    assert migrate.main([]) == 2
    assert query(db_url, "SELECT to_regclass('schema_migrations')") == [(None,)]


def test_edited_migration_is_detected(
    db_url: str, migrations_dir: Path, capsys: pytest.CaptureFixture[str]
):
    m = write(migrations_dir / "001_a.sql", "CREATE TABLE a (x int);")
    assert migrate.main([]) == 0

    write(m, "CREATE TABLE a (x bigint);")
    assert migrate.main([]) == 1
    assert "has changed since it was applied" in capsys.readouterr().err


def test_failed_migration_is_rolled_back(db_url: str, migrations_dir: Path):
    write(migrations_dir / "001_ok.sql", "CREATE TABLE ok (x int);")
    write(migrations_dir / "002_bad.sql", "CREATE TABLE half_done (x int);\nSELECT 1 / 0;")

    assert migrate.main([]) == 1
    assert query(db_url, "SELECT version FROM schema_migrations") == [("001_ok",)]
    assert query(
        db_url, "SELECT to_regclass('ok') IS NOT NULL, to_regclass('half_done') IS NULL"
    ) == [(True, True)]


def test_runs_in_file_name_order(db_url: str, migrations_dir: Path):
    # 002 only works if 001 ran first. Written in reverse on purpose.
    write(migrations_dir / "002_b.sql", "ALTER TABLE a ADD COLUMN y int;")
    write(migrations_dir / "001_a.sql", "CREATE TABLE a (x int);")
    assert migrate.main([]) == 0


def test_tables_from_later_migrations_are_readable_by_analyst(
    db_url: str, migrations_dir: Path
):
    for f in REAL_MIGRATIONS.glob("*.sql"):
        shutil.copy(f, migrations_dir)
    write(migrations_dir / "999_later.sql", "CREATE TABLE later (x int, y bigint GENERATED ALWAYS AS IDENTITY);")

    assert migrate.main([]) == 0
    assert query(db_url, "SELECT has_table_privilege('analyst', 'later', 'SELECT')") == [(True,)]
    assert query(db_url, "SELECT has_sequence_privilege('analyst', 'later_y_seq', 'SELECT')") == [(True,)]


# ---- permissions from 002_grants.sql and 003_forecast_raw.sql ----
PRIVILEGES = [
    # role,             table,               privilege, allowed
    # from 002_grants.sql
    ("collector",       "forecast_snapshot", "INSERT",  True),
    ("collector",       "forecast_value",    "INSERT",  True),
    ("collector",       "settled_slot",      "INSERT",  True),
    ("collector",       "settled_latest",    "SELECT",  True),
    ("collector",       "forecast_snapshot", "UPDATE",  False),
    ("collector",       "forecast_value",    "DELETE",  False),
    ("collector",       "settled_slot",      "DELETE",  False),
    ("analyst",         "forecast_value",    "SELECT",  True),
    ("analyst",         "forecast_value",    "INSERT",  False),
    ("analysis_runner", "settled_slot",      "SELECT",  True),
    ("analysis_runner", "settled_slot",      "INSERT",  False),
    # from 003_forecast_raw.sql
    ("collector",       "forecast_raw",      "INSERT",  True),
    ("collector",       "forecast_raw",      "SELECT",  True),
    ("collector",       "forecast_raw",      "DELETE",  False),
    ("analyst",         "forecast_raw",      "SELECT",  True),
    ("analyst",         "forecast_raw",      "INSERT",  False),
]


@pytest.mark.parametrize(("role", "table", "privilege", "allowed"), PRIVILEGES)
def test_role_privileges(db_url: str, role: str, table: str, privilege: str, allowed: bool):
    assert migrate.main([]) == 0
    assert query(
        db_url, "SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)
    ) == [(allowed,)]

# ---- forecast_raw (003) ----

def test_snapshot_without_slots_keeps_its_raw_body(db_url):
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-14 10:07Z', 'test', 0, NULL)"
        )
        conn.execute(
            "INSERT INTO forecast_raw (snapshot_id, body)"
            " SELECT snapshot_id, %s::jsonb FROM forecast_snapshot",
            ('{"data": [{"from": "2026-12-14T10:00Z"}]}',),
        )
        first_from = conn.execute(
            "SELECT body -> 'data' -> 0 ->> 'from' FROM forecast_raw"
        ).fetchone()
    assert first_from == ("2026-12-14T10:00Z",)


@pytest.mark.parametrize(("slot_count", "first_slot"),
                         [(0, "2026-12-14 10:00Z"),
                          (96, None)])
def test_first_slot_must_match_slot_count(db_url, slot_count, first_slot):
    assert migrate.main([]) == 0
    with pytest.raises(psycopg.errors.CheckViolation), psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-14 10:07Z', 'test', %s, %s)",
            (slot_count, first_slot),
        )


def test_raw_body_is_deleted_with_its_snapshot(db_url):
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-14 10:07Z', 'test', 0, NULL)"
        )
        conn.execute("INSERT INTO forecast_raw SELECT snapshot_id, '{}' FROM forecast_snapshot")
        conn.execute("DELETE FROM forecast_snapshot")
        remaining = conn.execute("SELECT count(*) FROM forecast_raw").fetchone()
    assert remaining == (0,)


def test_003_applies_to_a_database_that_already_has_snapshots(db_url, migrations_dir):
    for name in ("001_init.sql", "002_grants.sql"):
        shutil.copy(REAL_MIGRATIONS / name, migrations_dir)
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-14 10:07Z', 'test', 96, '2026-12-14 10:00Z')"
        )

    shutil.copy(REAL_MIGRATIONS / "003_forecast_raw.sql", migrations_dir)
    assert migrate.main([]) == 0


# ---- triggered_by in forecast_snapshot (004) ----

@pytest.mark.parametrize("triggered_by",
                         ["cron-job.org", "schedule", "manual"])
def test_valid_triggered_by_values_are_accepted(db_url, triggered_by):
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot, triggered_by)"
            " VALUES ('2026-12-17 17:45Z', 'test', 96, '2026-12-17 17:30Z', %s)",
            (triggered_by,),
        )
        assert conn.execute(
            "SELECT triggered_by FROM forecast_snapshot"
        ).fetchone() == (triggered_by,)


def test_no_triggered_by_is_accepted(db_url):
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-17 17:45Z', 'test', 96, '2026-12-17 17:30Z')",
        )
        assert conn.execute(
            "SELECT count (*), count(triggered_by) FROM forecast_snapshot"
        ).fetchone() == (1, 0)


@pytest.mark.parametrize("triggered_by",
                         ["cron", "Manual", ""])
def test_unknown_triggered_by_values_are_rejected(db_url, triggered_by):
    assert migrate.main([]) == 0
    with pytest.raises(psycopg.errors.CheckViolation), psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot, triggered_by)"
            " VALUES ('2026-12-17 17:45Z', 'test', 96, '2026-12-17 17:30Z', %s)",
            (triggered_by,),
        )


def test_older_snapshots_are_kept_and_triggered_by_is_null(db_url, migrations_dir):
    for name in ("001_init.sql", "002_grants.sql", "003_forecast_raw.sql"):
        shutil.copy(REAL_MIGRATIONS / name, migrations_dir)
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO forecast_snapshot (fetched_at, runner, slot_count, first_slot)"
            " VALUES ('2026-12-14 10:07Z', 'test', 96, '2026-12-14 10:00Z')"
        )
    shutil.copy(REAL_MIGRATIONS / "004_snapshot_trigger.sql", migrations_dir)
    assert migrate.main([]) == 0
    with psycopg.connect(db_url) as conn:
        assert conn.execute(
            "SELECT count(*), count(triggered_by) FROM forecast_snapshot"
        ).fetchone() == (1, 0)


# --- 005: sequence grants ---
PRIVILEGES_SEQUENCES = [
    # role,             privilege, allowed
    ("collector",       "USAGE",   False),
    ("collector",       "SELECT",  False),
    ("collector",       "UPDATE",  False),
    ("analyst",         "USAGE",   False),
    ("analyst",         "SELECT",  True),
    ("analyst",         "UPDATE",  False),
    ("analysis_runner", "USAGE",   False),
    ("analysis_runner", "SELECT",  False),
    ("analysis_runner", "UPDATE",  False),
]


@pytest.mark.parametrize(("role", "privilege", "allowed"), PRIVILEGES_SEQUENCES)
def test_sequence_privileges(db_url, role, privilege, allowed):
    sequence = "forecast_snapshot_snapshot_id_seq"
    assert migrate.main([]) == 0
    assert query(
        db_url, "SELECT has_sequence_privilege(%s, %s, %s)", (role, sequence, privilege)
    ) == [(allowed,)]
