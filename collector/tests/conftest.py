"""Database fixtures for the collector tests.

Like db/tests, these need a LOCAL Postgres and are skipped unless
TEST_ADMIN_DATABASE_URL is set.
"""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import migrate

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL")
ROLE_PASSWORD = os.environ.get("TEST_ROLE_PASSWORD", "localdev")
ROLES = ("neondb_owner", "collector", "analyst", "analysis_runner")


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
    """Create the four roles if they're missing, as on Neon."""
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
def collector_url(admin_url: str, roles: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A brand-new database with the real migrations applied.

    Yields a connection string for the `collector` role, so the tests also
    prove that its permissions are enough.
    """
    name = f"collect_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER neondb_owner").format(sql.Identifier(name)))

    def url_for(user: str) -> str:
        return make_conninfo(admin_url, dbname=name, user=user, password=ROLE_PASSWORD)

    monkeypatch.setenv("DATABASE_URL", url_for("neondb_owner"))
    assert migrate.main([]) == 0
    monkeypatch.delenv("DATABASE_URL")

    yield url_for("collector")

    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))