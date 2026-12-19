"""A throwaway local PostgreSQL for tests and development.

Runs initdb in a fresh temporary directory and starts the server on a Unix socket
only (listen_addresses=''), so nothing is reachable over the network. stop() removes
the directory. Needs the PostgreSQL server binaries (initdb, pg_ctl) on PATH.

With BACKEND_DB_PROFILE=neon (or managed=True) the cluster imitates a managed service
without superuser access, such as Neon: the bootstrap superuser is "cloud_admin", and
"postgres" is an ordinary login with CREATEROLE, CREATEDB and BYPASSRLS that owns the
databases it is given, like Neon's neondb_owner. Everything a test or the workspace
does as "postgres", migrations included, then runs without superuser rights.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

PORT = 54329


def available() -> bool:
    return bool(shutil.which("initdb") and shutil.which("pg_ctl"))


class EphemeralPostgres:
    def __init__(self, port: int = PORT, managed: bool | None = None):
        self.port = port
        if managed is None:
            managed = os.environ.get("BACKEND_DB_PROFILE", "standard").strip().lower() == "neon"
        self.managed = managed
        self.superuser = "cloud_admin" if managed else "postgres"
        # Short path: Unix socket paths are limited to about 104 bytes on macOS.
        self.dir = Path(tempfile.mkdtemp(prefix="pg", dir="/tmp" if os.path.isdir("/tmp") else None))
        self.data = self.dir / "d"
        self._env = {**os.environ, "LC_ALL": "C", "LANG": "C"}

    def start(self) -> "EphemeralPostgres":
        try:
            return self._start()
        except BaseException:
            self.stop()  # never leave a half-started cluster or its directory behind
            raise

    def _start(self) -> "EphemeralPostgres":
        run = dict(env=self._env, check=True, capture_output=True, text=True)
        subprocess.run(["initdb", "-D", str(self.data), "-U", self.superuser, "--auth=trust", "-E", "UTF8",
                        "--locale=C"], **run)
        # fsync off: a throwaway cluster, never real data.
        options = (f"-k {self.dir} -c listen_addresses='' -p {self.port} "
                   "-c fsync=off -c synchronous_commit=off -c full_page_writes=off "
                   "-c lock_timeout=30s")  # a locking regression fails instead of hanging
        subprocess.run(["pg_ctl", "-D", str(self.data), "-l", str(self.dir / "log"), "-w",
                        "-o", options, "start"], **run)
        if self.managed:
            self._admin("CREATE ROLE postgres LOGIN NOSUPERUSER CREATEROLE CREATEDB BYPASSRLS")
        return self

    def _admin(self, sql: str) -> None:
        import psycopg  # noqa: PLC0415
        with psycopg.connect(self.dsn(user=self.superuser), autocommit=True) as conn:
            conn.execute(sql)

    def dsn(self, dbname: str = "postgres", user: str = "postgres") -> str:
        return f"host={self.dir} port={self.port} dbname={dbname} user={user}"

    def create_database(self, name: str) -> str:
        """A new database owned by "postgres" (the superuser, or the managed-style owner)."""
        self._admin(f'CREATE DATABASE "{name}" OWNER postgres')
        return self.dsn(name)

    def stop(self) -> None:
        try:
            subprocess.run(["pg_ctl", "-D", str(self.data), "-m", "fast", "stop"], env=self._env,
                           capture_output=True, check=False)
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)
