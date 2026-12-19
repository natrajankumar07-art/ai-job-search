"""Database access with tenant scoping.

Every query that touches tenant data runs inside Database.tenant(org_id, grant): one
transaction on a jobsearch_app_login connection that switches to the jobsearch_app role
(no table ownership, no BYPASSRLS) and then enters a tenant capability that PostgreSQL
bound to this exact backend and this exact transaction:

1. the app transaction reports pg_backend_pid() and its xid8 (pg_current_xact_id());
2. a trusted login (jobsearch_auth_login for a user session, jobsearch_worker_login for a
   job lease) asks PostgreSQL to issue a capability for that pid and xid. The issuer
   checks pg_locks/pg_stat_activity that the xid is held by that pid as
   jobsearch_app_login, plus the session or lease;
3. the app transaction consumes it once with app_enter_tenant(), and RLS re-checks the
   pid, xid, session or lease on every statement through app_current_org().

The capability id may be visible in pg_stat_activity; that is harmless, because no other
backend or transaction can ever match its binding. Nothing caller-controlled (no GUC)
takes part in authorization.

Database.owner() is for migrations and provisioning only. Request handlers never use it.

Driver: psycopg 3 with server-side parameter binding (the default Cursor). Parameter
values travel separately from the SQL text, so pg_stat_activity.query shows `$1`
placeholders, never tenant data, to the other backends of the same login. That is what
keeps in-flight tenant data unreadable on a database where `track_activities=off`
cannot be set (the "neon" profile, see backend/db/migrations/neon/README.md); on the
"standard" profile it is a second layer under track_activities=off. Automatic prepared
statements are off (prepare_threshold=None), so the code also runs through a
transaction-mode connection pooler such as Neon's PgBouncer endpoint.
"""

from __future__ import annotations

import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

APP_ROLE = "jobsearch_app"
APP_LOGIN = "jobsearch_app_login"
AUTH_LOGIN = "jobsearch_auth_login"
WORKER_LOGIN = "jobsearch_worker_login"
# The only role memberships each runtime login may have.
EXPECTED_MEMBERSHIPS = {APP_LOGIN: [APP_ROLE], AUTH_LOGIN: [], WORKER_LOGIN: []}
# The only role-level defaults a runtime login may have, per database profile. A login
# can ALTER ROLE its own defaults, so anything else, in the catalog or in the settings
# this session started with, means the login was tampered with.
#   standard: migration 0008 sets the superuser-only track_activities=off on each login.
#   neon:     no superuser exists, so no role-level default at all is expected; tenant
#             data stays out of pg_stat_activity through server-side parameter binding.
PROFILES = ("standard", "neon")
EXPECTED_ROLE_SETTINGS_BY_PROFILE = {"standard": ["track_activities=off"], "neon": []}
EXPECTED_ROLE_SETTINGS = EXPECTED_ROLE_SETTINGS_BY_PROFILE["standard"]  # kept for existing callers


def database_profile(value: str | None = None) -> str:
    """The database profile, from the argument or BACKEND_DB_PROFILE (default standard).
    Unknown values refuse to start rather than silently relaxing a check."""
    raw = (value if value is not None else os.environ.get("BACKEND_DB_PROFILE", "standard")).strip().lower()
    if raw not in PROFILES:
        raise ValueError(f"BACKEND_DB_PROFILE must be one of {', '.join(PROFILES)}")
    return raw

_LOGIN_CHECK = """
SELECT session_user::text AS login, r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb,
       r.rolreplication, r.rolinherit, r.rolcanlogin,
       ARRAY(SELECT g.rolname::text FROM pg_catalog.pg_auth_members m
               JOIN pg_catalog.pg_roles g ON g.oid = m.roleid
              WHERE m.member = r.oid ORDER BY 1) AS member_of,
       ARRAY(SELECT x FROM pg_catalog.pg_db_role_setting s, unnest(s.setconfig) x
              WHERE s.setrole = r.oid
                AND s.setdatabase IN (0, (SELECT d.oid FROM pg_catalog.pg_database d
                                           WHERE d.datname = current_database()))
              ORDER BY 1) AS role_settings,
       ARRAY(SELECT name || '=' || setting FROM pg_catalog.pg_settings
              WHERE source IN ('user', 'database user') ORDER BY 1) AS session_settings
  FROM pg_catalog.pg_roles r WHERE r.rolname = session_user
"""


class TenantRequired(Exception):
    """A tenant transaction could not be opened with a valid, bound capability."""


class LoginIdentityError(RuntimeError):
    """A runtime connection authenticated as an unexpected or over-privileged role."""


def _uuid(value) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        raise TenantRequired("organization id must be a UUID") from None


@dataclass(frozen=True)
class SessionGrant:
    """Tenant access for an authenticated browser session (its SHA-256 token digest)."""
    session_hash: str = field(repr=False)
    org_id: uuid.UUID


@dataclass(frozen=True)
class WorkerGrant:
    """Tenant access for a job this worker's control connection currently leases."""
    job_id: uuid.UUID
    worker: str


def connect(dsn: str):
    """A psycopg 3 connection: transactions as in psycopg2 (autocommit off), server-side
    parameter binding, and no automatic prepared statements."""
    import psycopg  # noqa: PLC0415 - backend dependency, imported only when used
    return psycopg.connect(dsn, prepare_threshold=None)


class PoolExhausted(RuntimeError):
    pass


class _Pool:
    """A small thread-safe pool with psycopg2's ThreadedConnectionPool semantics: no
    background threads (serverless friendly), connect errors raised to the caller at
    once, and a connection that is closed or mid-transaction is discarded, not reused."""

    def __init__(self, dsn: str, minconn: int, maxconn: int):
        self._dsn, self._max = dsn, maxconn
        self._idle: list = []
        self._used = 0
        self._lock = threading.Lock()
        try:
            for _ in range(minconn):
                self._idle.append(connect(dsn))
        except BaseException:
            self.closeall()
            raise

    def getconn(self):
        with self._lock:
            while self._idle:
                conn = self._idle.pop()
                if not conn.closed:
                    self._used += 1
                    return conn
            if self._used >= self._max:
                raise PoolExhausted("connection pool exhausted")
            self._used += 1
        try:
            return connect(self._dsn)
        except BaseException:
            with self._lock:
                self._used -= 1
            raise

    def putconn(self, conn) -> None:
        from psycopg.pq import TransactionStatus  # noqa: PLC0415
        with self._lock:
            self._used -= 1
            if not conn.closed and conn.info.transaction_status == TransactionStatus.IDLE:
                self._idle.append(conn)
                return
        if not conn.closed:
            conn.close()

    def closeall(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()


class Database:
    def __init__(self, dsn: str, *, auth_dsn: str | None = None, worker_dsn: str | None = None,
                 owner_dsn: str | None = None, minconn: int = 1, maxconn: int = 10,
                 verify_logins: bool = False, profile: str | None = None):
        import psycopg  # noqa: PLC0415 - backend dependency, imported only when used
        from psycopg.rows import dict_row  # noqa: PLC0415
        from psycopg.types.json import Jsonb  # noqa: PLC0415
        self._psycopg = psycopg
        self._dict_row = dict_row
        self._jsonb = Jsonb
        self.profile = database_profile(profile)
        self.expected_role_settings = EXPECTED_ROLE_SETTINGS_BY_PROFILE[self.profile]
        self.dsn = dsn
        self._pool = self._auth_pool = self._owner_pool = None
        self._worker_conn = None
        self._worker_lock = threading.Lock()
        try:
            self._pool = _Pool(dsn, minconn, maxconn)
            self._auth_pool = _Pool(auth_dsn, minconn, maxconn) if auth_dsn else None
            self._owner_pool = _Pool(owner_dsn, minconn, maxconn) if owner_dsn else None
        except BaseException:
            self.close()
            raise
        # The worker's lease identity lives in its control backend, so it is one
        # persistent connection, never a pool (and never a transaction-mode pooler).
        self._worker_dsn = worker_dsn
        if verify_logins:
            try:
                self.verify_logins()
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        for pool in (self._pool, self._auth_pool, self._owner_pool):
            if pool is not None:
                pool.closeall()
        with self._worker_lock:
            if self._worker_conn is not None and not self._worker_conn.closed:
                self._worker_conn.close()
            self._worker_conn = None

    @contextmanager
    def _connection(self, pool=None):
        pool = pool or self._pool
        conn = pool.getconn()
        try:
            yield conn
        finally:
            if not conn.closed:
                conn.rollback()  # never return a connection mid-transaction
            pool.putconn(conn)

    def _check_login(self, conn, expected: str) -> None:
        """Fail closed unless the connection authenticated as `expected` and that login
        still has exactly its safe attributes, memberships and role settings (re-read every
        time), and that this session did not start under different role settings. A refused
        connection is closed, so it is discarded rather than reused once the login is repaired."""
        problem = Database._login_problem(conn, expected, self.expected_role_settings)
        if problem is not None:
            conn.close()
            raise LoginIdentityError(problem)

    @staticmethod
    def _login_problem(conn, expected: str, expected_settings=None) -> str | None:
        expected_settings = EXPECTED_ROLE_SETTINGS if expected_settings is None else list(expected_settings)
        with conn.cursor() as cur:
            cur.execute(_LOGIN_CHECK)
            row = cur.fetchone()
        if row is None or row[0] != expected:
            return f"database connection must authenticate as {expected}"
        (_, superuser, bypassrls, createrole, createdb, replication, inherit, canlogin, member_of,
         role_settings, session_settings) = row
        if superuser or bypassrls or createrole or createdb or replication or inherit or not canlogin:
            return f"database login {expected} has unsafe role attributes"
        if list(member_of or []) != EXPECTED_MEMBERSHIPS[expected]:
            return f"database login {expected} has unexpected role memberships"
        if list(role_settings or []) != expected_settings or list(session_settings or []) != expected_settings:
            return f"database login {expected} has unexpected role settings"
        return None

    def verify_logins(self) -> None:
        """Startup check of every configured runtime login."""
        with self._connection() as conn:
            self._check_login(conn, APP_LOGIN)
        if self._auth_pool is not None:
            with self._connection(self._auth_pool) as conn:
                self._check_login(conn, AUTH_LOGIN)
        if self._worker_dsn is not None:
            with self.worker():
                pass

    # Kept for callers of the Phase 2 API.
    verify_app_login = verify_logins

    @contextmanager
    def tenant(self, org_id, grant):
        """A transaction limited by a capability bound to this backend and transaction."""
        org = _uuid(org_id)
        if isinstance(grant, SessionGrant):
            if _uuid(grant.org_id) != org:
                raise TenantRequired("tenant grant belongs to another organization")
        elif not isinstance(grant, WorkerGrant):
            raise TenantRequired("a session or worker tenant grant is required")
        with self._connection() as conn:
            cur = conn.cursor(row_factory=self._dict_row)
            try:
                self._check_login(conn, APP_LOGIN)
                cur.execute(f"SET LOCAL ROLE {APP_ROLE}")
                cur.execute("SELECT pg_backend_pid() AS pid, pg_current_xact_id()::text AS xid")
                bound = cur.fetchone()
                context = self._issue(grant, org, bound["pid"], bound["xid"])
                if context is None:
                    raise TenantRequired("tenant access could not be verified")
                cur.execute("SELECT app_enter_tenant(%s) AS org_id", (context,))
                if cur.fetchone()["org_id"] != uuid.UUID(org):
                    raise TenantRequired("tenant capability is invalid, expired or belongs to another organization")
                yield cur
                conn.commit()
            except BaseException:
                if not conn.closed:
                    conn.rollback()
                raise
            finally:
                cur.close()

    def _issue(self, grant, org: str, pid: int, xid: str):
        if isinstance(grant, SessionGrant):
            with self.auth() as cur:
                cur.execute("SELECT auth_issue_tenant_context(%s,%s,%s,%s::xid8) AS context_id",
                            (grant.session_hash, org, pid, xid))
                return cur.fetchone()["context_id"]
        with self.worker() as cur:
            cur.execute("SELECT worker_issue_tenant_context(%s,%s,%s::xid8) AS context_id",
                        (str(grant.job_id), pid, xid))
            return cur.fetchone()["context_id"]

    @contextmanager
    def app(self):
        """A transaction as the application role with no tenant capability: row-level
        security shows it no tenant rows."""
        with self._connection() as conn:
            cur = conn.cursor(row_factory=self._dict_row)
            try:
                self._check_login(conn, APP_LOGIN)
                cur.execute(f"SET LOCAL ROLE {APP_ROLE}")
                yield cur
                conn.commit()
            except BaseException:
                if not conn.closed:
                    conn.rollback()
                raise
            finally:
                cur.close()

    @contextmanager
    def owner(self):
        """Schema owner: migrations and provisioning only. Never used by request handlers."""
        if self._owner_pool is None:
            raise RuntimeError("no owner database connection is configured")
        with self._connection(self._owner_pool) as conn:
            cur = conn.cursor(row_factory=self._dict_row)
            try:
                yield cur
                conn.commit()
            except BaseException:
                if not conn.closed:
                    conn.rollback()
                raise
            finally:
                cur.close()

    @contextmanager
    def auth(self):
        """Trusted authentication service connection (API only, never the worker)."""
        if self._auth_pool is None:
            raise RuntimeError("trusted authentication database role is not configured")
        with self._connection(self._auth_pool) as conn:
            cur = conn.cursor(row_factory=self._dict_row)
            try:
                self._check_login(conn, AUTH_LOGIN)
                yield cur
                conn.commit()
            except BaseException:
                if not conn.closed:
                    conn.rollback()
                raise
            finally:
                cur.close()

    @contextmanager
    def worker(self):
        """The worker's control connection, authenticated as jobsearch_worker_login. Its
        backend holds the worker's lease key; a reconnect starts a new identity, and
        leases held under the old one can no longer be used (they expire and are retried)."""
        if self._worker_dsn is None:
            raise RuntimeError("worker database login is not configured")
        with self._worker_lock:
            conn = self._worker_conn
            if conn is None or conn.closed:
                conn = self._worker_conn = connect(self._worker_dsn)
            cur = conn.cursor(row_factory=self._dict_row)
            try:
                self._check_login(conn, WORKER_LOGIN)
                yield cur
                conn.commit()
            except BaseException as exc:
                if not conn.closed:
                    conn.rollback()
                if isinstance(exc, (self._psycopg.OperationalError, self._psycopg.InterfaceError)):
                    conn.close()
                raise
            finally:
                cur.close()

    def claim_job(self, *, worker: str, lease_seconds: int, kinds) -> dict | None:
        with self.worker() as cur:
            cur.execute("SELECT * FROM worker_claim_job(%s, %s, %s)", (worker, lease_seconds, list(kinds)))
            return cur.fetchone()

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
        return self._jsonb(value)
