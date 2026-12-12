"""Apply the SQL files in db/migrations to a Postgres database, in order, once each.

Usage (PowerShell):
    $env:DATABASE_URL = "<owner connection string>"
    python db/migrate.py [--dry-run]
"""

import argparse
import hashlib
import os
import sys
from pathlib import Path
from typing import LiteralString, cast

import psycopg

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
OWNER_ROLE = os.environ.get("MIGRATION_OWNER", "neondb_owner")

CREATE_TRACKING_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     text        PRIMARY KEY,
    checksum    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
)
"""


def checksum(path: Path) -> str:
    """SHA-256 of the file's text.

    read_text() turns Windows line endings into plain \\n, so a checkout on
    Windows and one on Linux (CI) give the same hash.
    """
    text = path.read_text(encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="list pending migrations without applying them",
    )
    args = parser.parse_args(argv)

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("Set DATABASE_URL to the owner role's connection string.", file=sys.stderr)
        return 2

    # autocommit=True because python with psycopg does not commit by default unlike psql
    # connect_timeout=15 because Neon scales to 0
    with psycopg.connect(url, autocommit=True, connect_timeout=15) as conn:
        # Get current user and check
        row = conn.execute("SELECT current_user").fetchone()
        user = row[0] if row else None
        if user != OWNER_ROLE:
            print(
                f"Connected as {user!r}, but migrations must run as {OWNER_ROLE!r}.",
                file=sys.stderr,
            )
            return 2

        # Create schema_migrations (if not exists) and get applied migrations
        conn.execute(CREATE_TRACKING_TABLE)
        rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
        applied = {version: digest for version, digest in rows}

        # Work out which migrations are pending and exit if file has changed
        pending: list[Path] = []
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = path.stem                      # "001_init"
            if version not in applied:
                pending.append(path)
            elif applied[version] != checksum(path):
                print(
                    f"{path.name} has changed since it was applied. "
                    "Undo the edit and put the change in a new migration.",
                    file=sys.stderr,
                )
                return 1

        # If all migrated exit
        if not pending:
            print("Database is up to date.")
            return 0

        # Apply pending migrations
        for path in pending:
            if args.dry_run:
                print(f"Would apply {path.name}")
                continue
            print(f"Applying {path.name} ... ", end="", flush=True)
            try:
                with conn.transaction():  # BEGIN; COMMIT at the end, or ROLLBACK on error
                    # Trusted: my migration file, reviewed in git, not user input.
                    migration_sql = cast(LiteralString, path.read_text(encoding="utf-8"))
                    conn.execute(migration_sql)  # execute file
                    # Record migration
                    conn.execute(
                        "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                        (path.stem, checksum(path)),
                    )
            except psycopg.Error as exc:
                print("FAILED")
                print(f"{path.name} was rolled back: {exc}", file=sys.stderr)
                return 1
            print("done")

    return 0


if __name__ == "__main__":
    sys.exit(main())
