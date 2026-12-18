"""Database access with tenant scoping.

Every query that touches tenant data runs inside Database.tenant(org_id): one
transaction that switches to the jobsearch_app role (no table ownership, no
BYPASSRLS) and sets app.org_id with SET LOCAL. Row-level security then limits every
statement to that organization, whatever the query says; both settings end with the
transaction, so a pooled connection never carries a tenant into the next request.

Database.owner() is for migrations and provisioning only (creating users,
organizations and memberships). Request handlers never use it.
"""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager

APP_ROLE = "jobsearch_app"


class TenantRequired(Exception):
    """A tenant transaction was opened without a valid organization id."""


def _uuid(value) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        raise TenantRequired("organization id must be a UUID") from None


class Database:
    def __init__(self, dsn: str, *, minconn: int = 1, maxconn: int = 10):
        import psycopg2  # noqa: PLC0415 - backend dependency, imported only when used
        import psycopg2.extras  # noqa: PLC0415
        import psycopg2.pool  # noqa: PLC0415
        psycopg2.extras.register_uuid()
        self._psycopg2 = psycopg2
        self._extras = psycopg2.extras
        self.dsn = dsn
        self._pool = psycopg2.pool.ThreadedConnectionPool(minconn, maxconn, dsn)
        self._lock = threading.Lock()

    def close(self) -> None:
        self._pool.closeall()

    @contextmanager
    def _connection(self):
        conn = self._pool.getconn()
        try:
            yield conn
        finally:
            if not conn.closed:
                conn.rollback()  # never return a connection mid-transaction
            self._pool.putconn(conn)

    @contextmanager
    def tenant(self, org_id):
        """A transaction limited to one organization by row-level security."""
        org = _uuid(org_id)
        with self._connection() as conn:
            cur = conn.cursor(cursor_factory=self._extras.RealDictCursor)
            try:
                cur.execute(f"SET LOCAL ROLE {APP_ROLE}")
                cur.execute("SELECT set_config('app.org_id', %s, true)", (org,))
                yield cur
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cur.close()

    @contextmanager
    def app(self):
        """A transaction as the application role with no organization set: row-level
        security shows it no tenant rows. Used for membership checks and job claims,
        which go through narrow SECURITY DEFINER functions."""
        with self._connection() as conn:
            cur = conn.cursor(cursor_factory=self._extras.RealDictCursor)
            try:
                cur.execute(f"SET LOCAL ROLE {APP_ROLE}")
                yield cur
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cur.close()

    @contextmanager
    def owner(self):
        """Schema owner: migrations and provisioning only. Never used by request handlers."""
        with self._connection() as conn:
            cur = conn.cursor(cursor_factory=self._extras.RealDictCursor)
            try:
                yield cur
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                cur.close()

    def ping(self) -> bool:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            return cur.fetchone()[0] == 1

    def schema_version(self) -> int:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('schema_migrations')")
            if cur.fetchone()[0] is None:
                return 0
            cur.execute("SELECT coalesce(max(version), 0) FROM schema_migrations")
            return cur.fetchone()[0]

    def json(self, value):
        """Wrap a value for a json/jsonb parameter."""
        return self._extras.Json(value)
