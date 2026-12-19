"""Apply the SQL migrations in backend/db/migrations, in order, each in one transaction.

    python3 -m backend.db.migrate                    # apply pending migrations
    python3 -m backend.db.migrate --status           # list applied and pending
    python3 -m backend.db.migrate --profile neon     # managed PostgreSQL without a superuser

The connection comes from DATABASE_URL (a libpq URL or keyword string) and must be the
schema owner, not the application role. A migration that was applied and later edited
is refused: its checksum no longer matches.

Profiles (--profile, or BACKEND_DB_PROFILE; default standard):
  standard  every file in migrations/, applied by a superuser. Unchanged.
  neon      the same files, except that a file with the same name in migrations/neon/
            replaces the original. Only the steps that need a superuser have such a
            variant (see migrations/neon/README.md). A variant is recorded as
            "<name>@neon" with its own checksum, so a database migrated under one profile
            refuses to be migrated under the other.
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
PROFILES = ("standard", "neon")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    variant: str | None = None  # the profile whose replacement file this is, if any

    @property
    def recorded_name(self) -> str:
        return f"{self.name}@{self.variant}" if self.variant else self.name

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


class MigrationError(Exception):
    pass


def profile_name(profile: str | None = None) -> str:
    value = (profile if profile is not None else os.environ.get("BACKEND_DB_PROFILE", "standard")).strip().lower()
    if value not in PROFILES:
        raise MigrationError(f"unknown migration profile {value!r}; expected one of {', '.join(PROFILES)}")
    return value


def discover(folder: Path = MIGRATIONS, profile: str | None = "standard") -> list[Migration]:
    """The migrations of a profile, in order. The default lists the standard files only."""
    found = _discover_folder(folder)
    profile = profile_name(profile)
    if profile == "standard":
        return found
    overrides = {m.path.name: m for m in _discover_folder(folder / profile)} if (folder / profile).is_dir() else {}
    by_name = {m.path.name for m in found}
    stray = sorted(set(overrides) - by_name)
    if stray:
        raise MigrationError(f"{profile} variant has no original migration: {', '.join(stray)}")
    return [Migration(m.version, m.name, overrides[m.path.name].path, profile) if m.path.name in overrides else m
            for m in found]


def _discover_folder(folder: Path) -> list[Migration]:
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


def _check_applied(m: Migration, name: str, checksum: str) -> None:
    if name != m.recorded_name and name.split("@")[0] == m.name:
        raise MigrationError(f"migration {m.version:04d}_{m.name} was applied as {name!r}: this database "
                             f"belongs to another migration profile")
    if checksum != m.checksum:
        raise MigrationError(f"migration {m.version:04d}_{m.name} changed after it was applied")


def pending(conn, folder: Path = MIGRATIONS, profile: str | None = None) -> list[Migration]:
    done = applied(conn)
    out = []
    for m in discover(folder, profile_name(profile)):
        if m.version in done:
            _check_applied(m, *done[m.version])
        else:
            out.append(m)
    return out


def migrate(conn, folder: Path = MIGRATIONS, profile: str | None = None) -> list[str]:
    """Apply every pending migration; return their names. Stops at the first failure,
    which is rolled back in full."""
    done = []
    for m in pending(conn, folder, profile):
        try:
            with conn.cursor() as cur:
                # One migration runner at a time: a table lock that only the schema owner can
                # take (an advisory lock could be held by any login of the cluster).
                cur.execute("LOCK TABLE schema_migrations IN SHARE ROW EXCLUSIVE MODE")
                cur.execute("SELECT name, checksum FROM schema_migrations WHERE version = %s", (m.version,))
                row = cur.fetchone()
                if row is not None:  # applied by a concurrent runner while this one waited
                    _check_applied(m, *row)
                    conn.rollback()
                    continue
                cur.execute(m.sql)
                cur.execute("INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                            (m.version, m.recorded_name, m.checksum))
            conn.commit()
        except Exception as exc:
            conn.rollback()
            raise MigrationError(f"migration {m.version:04d}_{m.name} failed: {type(exc).__name__}: "
                                 f"{str(exc).strip().splitlines()[0] if str(exc).strip() else ''}") from exc
        done.append(f"{m.version:04d}_{m.recorded_name}")
    return done


def head_version(folder: Path = MIGRATIONS) -> int:
    found = discover(folder)
    return found[-1].version if found else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--status", action="store_true", help="list applied and pending migrations")
    ap.add_argument("--profile", choices=PROFILES, default=None,
                    help="standard (superuser PostgreSQL) or neon (no superuser); default BACKEND_DB_PROFILE or standard")
    args = ap.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    from backend.app.db import connect  # noqa: PLC0415 - backend dependency, imported only when used
    try:
        profile = profile_name(args.profile)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    conn = connect(url)
    try:
        if args.status:
            done = applied(conn)
            for m in discover(profile=profile):
                state = "applied" if m.version in done else "pending"
                print(f"{state}  {m.version:04d}_{m.recorded_name}")
            return 0
        names = migrate(conn, profile=profile)
        print("applied: " + ", ".join(names) if names else "up to date")
        return 0
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
