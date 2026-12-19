"""A throwaway local PostgreSQL for tests and development.

Runs initdb in a fresh temporary directory and starts the server on a Unix socket
only (listen_addresses=''), so nothing is reachable over the network. stop() removes
the directory. Needs the PostgreSQL server binaries (initdb, pg_ctl) on PATH.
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
    def __init__(self, port: int = PORT):
        self.port = port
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
        subprocess.run(["initdb", "-D", str(self.data), "-U", "postgres", "--auth=trust", "-E", "UTF8",
                        "--locale=C"], **run)
        # fsync off: a throwaway cluster, never real data.
        options = (f"-k {self.dir} -c listen_addresses='' -p {self.port} "
                   "-c fsync=off -c synchronous_commit=off -c full_page_writes=off "
                   "-c lock_timeout=30s")  # a locking regression fails instead of hanging
        subprocess.run(["pg_ctl", "-D", str(self.data), "-l", str(self.dir / "log"), "-w",
                        "-o", options, "start"], **run)
        return self

    def dsn(self, dbname: str = "postgres", user: str = "postgres") -> str:
        return f"host={self.dir} port={self.port} dbname={dbname} user={user}"

    def create_database(self, name: str) -> str:
        import psycopg2  # noqa: PLC0415
        conn = psycopg2.connect(self.dsn())
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
        conn.close()
        return self.dsn(name)

    def stop(self) -> None:
        try:
            subprocess.run(["pg_ctl", "-D", str(self.data), "-m", "fast", "stop"], env=self._env,
                           capture_output=True, check=False)
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)
