"""Apply the SQL migrations in backend/db/migrations, in order, each in one transaction.

    python3 -m backend.db.migrate              # apply pending migrations
    python3 -m backend.db.migrate --status     # list applied and pending

The connection comes from DATABASE_URL (a libpq URL or keyword string) and must be the
schema owner, not the application role. A migration that was applied and later edited
is refused: its checksum no longer matches.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


class MigrationError(Exception):
    pass


def discover(folder: Path = MIGRATIONS) -> list[Migration]:
    found = []
    for path in sorted(folder.glob("*.sql")):
        m = NAME.match(path.name)
        if not m:
            raise MigrationError(f"bad migration file name: {path.name} (expected NNNN_name.sql)")
        found.append(Migration(int(m.group(1)), m.group(2), path))
    versions = [m.version for m in found]
    if len(set(versions)) != len(versions):
        raise MigrationError("two migrations share a version number")
    return found


def _ensure_table(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     integer PRIMARY KEY,
            name        text NOT NULL,
            checksum    text NOT NULL,
            applied_at  timestamptz NOT NULL DEFAULT now()
        )""")


def applied(conn) -> dict[int, tuple[str, str]]:
    with conn.cursor() as cur:
        _ensure_table(cur)
        cur.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version")
        rows = {v: (n, c) for v, n, c in cur.fetchall()}
    conn.commit()
    return rows


def pending(conn, folder: Path = MIGRATIONS) -> list[Migration]:
    done = applied(conn)
    out = []
    for m in discover(folder):
        if m.version in done:
            name, checksum = done[m.version]
            if checksum != m.checksum:
                raise MigrationError(f"migration {m.version:04d}_{m.name} changed after it was applied")
        else:
            out.append(m)
    return out


def migrate(conn, folder: Path = MIGRATIONS) -> list[str]:
    """Apply every pending migration; return their names. Stops at the first failure,
    which is rolled back in full."""
    done = []
    for m in pending(conn, folder):
        try:
            with conn.cursor() as cur:
                # One migration runner at a time.
                cur.execute("SELECT pg_advisory_xact_lock(7300423)")
                cur.execute(m.sql)
                cur.execute("INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                            (m.version, m.name, m.checksum))
            conn.commit()
        except Exception as exc:
            conn.rollback()
            raise MigrationError(f"migration {m.version:04d}_{m.name} failed: {type(exc).__name__}: "
                                 f"{str(exc).strip().splitlines()[0] if str(exc).strip() else ''}") from exc
        done.append(f"{m.version:04d}_{m.name}")
    return done


def head_version(folder: Path = MIGRATIONS) -> int:
    found = discover(folder)
    return found[-1].version if found else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", action="store_true", help="list applied and pending migrations")
    args = ap.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    import psycopg2  # noqa: PLC0415 - backend dependency, imported only when used
    conn = psycopg2.connect(url)
    try:
        if args.status:
            done = applied(conn)
            for m in discover():
                print(f"{'applied' if m.version in done else 'pending'}  {m.version:04d}_{m.name}")
            return 0
        names = migrate(conn)
        print("applied: " + ", ".join(names) if names else "up to date")
        return 0
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
