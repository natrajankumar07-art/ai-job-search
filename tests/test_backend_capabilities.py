"""Adversarial PostgreSQL tests for Phase 3 tenant capabilities, worker identity and role
hardening (findings C-1, H-1, H-2, M-1, M-2, L-1, L-2, L-3 of the Phase 3 review).

Everything runs against a disposable local cluster with the real restricted login roles
(jobsearch_app_login, jobsearch_auth_login, jobsearch_worker_login). Synthetic data only.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import psycopg
    import psycopg.errors
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    from starlette.testclient import TestClient
    from backend.db import ephemeral, migrate
    from backend.api.app import create_app
    from backend.api import app as api_module
    from backend.api.auth import SessionAuthenticator
    from backend.app import jobs, provisioning
    from backend.app.db import (Database, LoginIdentityError, SessionGrant, TenantRequired, WorkerGrant)
    from backend.app.environment import EnvironmentNotSet, backend_environment
    from backend.app.worker import Worker, main as worker_main
    DEPS = ephemeral.available()
except ImportError:
    DEPS = False

if not DEPS and os.environ.get("BACKEND_AUTH_TESTS_REQUIRED") == "1":
    raise RuntimeError("capability tests require psycopg, Starlette, argon2-cffi and PostgreSQL binaries")

PORT = 54333


def applied_names(*versions: int) -> list[str]:
    """Names migrate() reports for these versions under the profile being tested."""
    return [f"{m.version:04d}_{m.recorded_name}" for m in migrate.discover(profile=migrate.profile_name())
            if m.version in versions]


NEON = migrate.profile_name() == "neon" if DEPS else False


def digest() -> str:
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()


@unittest.skipUnless(DEPS, "requires psycopg, Starlette and PostgreSQL binaries")
class CapabilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pg = ephemeral.EphemeralPostgres(port=PORT).start()
        cls.addClassCleanup(cls.pg.stop)  # also when the rest of the setup fails
        cls.dsn = cls.pg.create_database("capabilities")
        conn = psycopg.connect(cls.dsn)
        migrate.migrate(conn)
        conn.close()
        cls.app_dsn = cls.login("jobsearch_app_login")
        cls.auth_dsn = cls.login("jobsearch_auth_login")
        cls.worker_dsn = cls.login("jobsearch_worker_login")
        cls.db = Database(cls.app_dsn, auth_dsn=cls.auth_dsn, worker_dsn=cls.worker_dsn, owner_dsn=cls.dsn,
                          maxconn=8, verify_logins=True)
        with cls.db.owner() as cur:
            cls.org_a = provisioning.create_organization(cur, name="Synthetic A")["id"]
            cls.org_b = provisioning.create_organization(cur, name="Synthetic B")["id"]
            cls.user_a = provisioning.create_user(cur, email=f"a-{uuid.uuid4()}@example.test")["id"]
            cls.user_b = provisioning.create_user(cur, email=f"b-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=cls.org_a, user_id=cls.user_a, role="owner")
            provisioning.add_member(cur, org_id=cls.org_b, user_id=cls.user_b, role="owner")
            for org, name in ((cls.org_a, "A-row"), (cls.org_b, "B-row")):
                cur.execute("""INSERT INTO candidate_profiles(org_id,display_name,data,is_synthetic)
                               VALUES (%s,%s,'{}',true)""", (org, name))
        cls.session_a = cls.new_session(cls.user_a)
        cls.session_b = cls.new_session(cls.user_b)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.pg.stop()

    @classmethod
    def login(cls, role: str) -> str:
        return cls.dsn.replace("user=postgres", f"user={role}")

    @classmethod
    def new_session(cls, user) -> str:
        h = digest()
        with cls.db.owner() as cur:
            cur.execute("""INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at)
                           VALUES (%s,%s,%s,now()+interval '1 hour')""", (h, user, digest()))
        return h

    # --- raw access, exactly as a compromised application connection would have it -------

    @contextmanager
    def raw_app(self):
        """A jobsearch_app_login transaction under SET LOCAL ROLE jobsearch_app with an xid."""
        conn = psycopg.connect(self.app_dsn)
        cur = conn.cursor(row_factory=dict_row)
        try:
            cur.execute("SET LOCAL ROLE jobsearch_app")
            cur.execute("SELECT pg_backend_pid() AS pid, pg_current_xact_id()::text AS xid")
            bound = cur.fetchone()
            yield conn, cur, bound["pid"], bound["xid"]
        finally:
            conn.close()

    def issue(self, session_hash, org, pid, xid):
        with self.db.auth() as cur:
            cur.execute("SELECT auth_issue_tenant_context(%s,%s,%s,%s::xid8) AS c", (session_hash, org, pid, xid))
            return cur.fetchone()["c"]

    @staticmethod
    def visible(cur) -> list[str]:
        cur.execute("SELECT display_name FROM candidate_profiles ORDER BY 1")
        return [r["display_name"] for r in cur.fetchall()]

    @staticmethod
    def denied(cur, sql, args=(), error=None):
        error = error or psycopg.errors.InsufficientPrivilege
        cur.execute("SAVEPOINT probe")
        try:
            cur.execute(sql, args)
            if cur.description:
                cur.fetchall()
        except error:
            cur.execute("ROLLBACK TO SAVEPOINT probe")
            return True
        cur.execute("ROLLBACK TO SAVEPOINT probe")
        return False

    def enqueue(self, org, kind="ingest_posting", payload=None) -> uuid.UUID:
        with self.db.owner() as cur:
            cur.execute("""INSERT INTO background_jobs(org_id,kind,payload,idempotency_key,max_attempts)
                           VALUES (%s,%s,%s::jsonb,%s,3) RETURNING id""",
                        (org, kind, Jsonb(payload or {}), str(uuid.uuid4())))
            return cur.fetchone()["id"]

    def drain(self):
        with self.db.owner() as cur:
            cur.execute("UPDATE background_jobs SET status='cancelled', locked_until=NULL WHERE status IN ('queued','running')")

    def new_worker_db(self) -> Database:
        db = Database(self.app_dsn, worker_dsn=self.worker_dsn, maxconn=4, verify_logins=True)
        self.addCleanup(db.close)
        return db


class TenantCapabilityReplayTests(CapabilityTest):
    """C-1: a capability is bound to one backend and one transaction and consumed once."""

    def test_stolen_capability_cannot_be_replayed(self):
        attacker = psycopg.connect(self.app_dsn)
        attacker.autocommit = True
        acur = attacker.cursor(row_factory=dict_row)
        self.addCleanup(attacker.close)
        with self.raw_app() as (victim, vcur, pid, xid):
            # 1. A legitimate capability for organization B, bound to the victim backend.
            context = self.issue(self.session_b, self.org_b, pid, xid)
            self.assertIsNotNone(context)
            vcur.execute("SELECT app_enter_tenant(%s) AS org", (str(context),))
            self.assertEqual(vcur.fetchone()["org"], self.org_b)
            # 2. The original exposure is closed (N-1): a compromised app_login backend no
            #    longer sees the victim's SQL text. Assume the id leaked some other way
            #    (a log line, a crash report) and replay it anyway.
            acur.execute("SELECT query FROM pg_stat_activity WHERE pid = %s", (pid,))
            self.assertNotIn(str(context), acur.fetchone()["query"] or "")
            stolen = str(context)
            # 7. Legitimate access works inside the bound transaction, and only for B.
            self.assertEqual(self.visible(vcur), ["B-row"])

            # 3. Replay from a second backend, while the victim transaction is still open.
            attacker.autocommit = False
            acur.execute("SET LOCAL ROLE jobsearch_app")
            acur.execute("SELECT pg_current_xact_id()")
            acur.execute("SELECT app_enter_tenant(%s) AS org", (stolen,))
            self.assertIsNone(acur.fetchone()["org"])
            acur.execute("SELECT set_config('app.tenant_context', %s, true)", (stolen,))  # retired GUC
            acur.execute("SELECT set_config('app.org_id', %s, true)", (str(self.org_b),))  # retired GUC
            acur.execute("SELECT app_current_org() AS org")
            self.assertIsNone(acur.fetchone()["org"])
            self.assertEqual(self.visible(acur), [])  # 6. no tenant rows at all
            self.assertTrue(self.denied(acur, "INSERT INTO candidate_profiles(org_id,display_name,data) "
                                              "VALUES (%s,'forged','{}')", (self.org_b,)))
            attacker.rollback()

            # 4. Replay on the original backend after consumption: refused, single use.
            vcur.execute("SELECT app_enter_tenant(%s) AS org", (stolen,))
            self.assertIsNone(vcur.fetchone()["org"])
            victim.commit()

            # 5. Reuse in another transaction on the same backend after commit.
            vcur.execute("SET LOCAL ROLE jobsearch_app")
            vcur.execute("SELECT pg_current_xact_id()")
            vcur.execute("SELECT app_enter_tenant(%s) AS org", (stolen,))
            self.assertIsNone(vcur.fetchone()["org"])
            self.assertEqual(self.visible(vcur), [])
            victim.rollback()

    def test_capability_dies_with_a_rolled_back_transaction(self):
        with self.raw_app() as (conn, cur, pid, xid):
            context = self.issue(self.session_a, self.org_a, pid, xid)
            cur.execute("SELECT app_enter_tenant(%s) AS org", (str(context),))
            self.assertEqual(cur.fetchone()["org"], self.org_a)
            conn.rollback()
            cur.execute("SET LOCAL ROLE jobsearch_app")
            cur.execute("SELECT pg_current_xact_id()")
            cur.execute("SELECT app_enter_tenant(%s) AS org", (str(context),))
            self.assertIsNone(cur.fetchone()["org"])
            self.assertEqual(self.visible(cur), [])

    def test_unconsumed_capability_cannot_be_taken_by_another_backend(self):
        # Even before the victim consumes it, another backend cannot (no race window).
        with self.raw_app() as (_victim, _vcur, pid, xid), self.raw_app() as (_a, acur, _apid, _axid):
            context = self.issue(self.session_b, self.org_b, pid, xid)
            acur.execute("SELECT app_enter_tenant(%s) AS org", (str(context),))
            self.assertIsNone(acur.fetchone()["org"])
            self.assertEqual(self.visible(acur), [])

    def test_issuer_refuses_bindings_it_cannot_verify(self):
        with self.raw_app() as (_conn, _cur, pid, xid), self.raw_app() as (_c2, _cur2, pid2, xid2):
            self.assertIsNone(self.issue(self.session_b, self.org_b, pid2, xid))   # xid of another pid
            self.assertIsNone(self.issue(self.session_b, self.org_b, pid, str(int(xid) - 1)))  # not its xid
            self.assertIsNone(self.issue(self.session_b, self.org_a, pid, xid))    # not a member of A
            self.assertIsNone(self.issue(digest(), self.org_b, pid, xid))          # no such session
            self.assertIsNotNone(self.issue(self.session_b, self.org_b, pid, xid))
            self.assertIsNone(self.issue(self.session_b, self.org_b, pid, xid))    # one per transaction
        # A backend that is not jobsearch_app_login (here, the superuser) is refused.
        owner = psycopg.connect(self.dsn)
        self.addCleanup(owner.close)
        with owner.cursor() as cur:
            cur.execute("SELECT pg_backend_pid(), pg_current_xact_id()::text")
            opid, oxid = cur.fetchone()
            self.assertIsNone(self.issue(self.session_b, self.org_b, opid, oxid))

    def test_revoked_session_or_membership_stops_an_open_transaction(self):
        session = self.new_session(self.user_b)
        with self.raw_app() as (_conn, cur, pid, xid):
            context = self.issue(session, self.org_b, pid, xid)
            cur.execute("SELECT app_enter_tenant(%s)", (str(context),))
            self.assertEqual(self.visible(cur), ["B-row"])
            with self.db.owner() as owner:
                owner.execute("UPDATE auth_sessions SET revoked_at=now() WHERE token_hash=%s", (session,))
            self.assertEqual(self.visible(cur), [])  # re-validated during RLS evaluation

    def test_database_tenant_wrapper_uses_bound_capabilities(self):
        with self.db.tenant(self.org_a, SessionGrant(session_hash=self.session_a, org_id=self.org_a)) as cur:
            self.assertEqual(self.visible(cur), ["A-row"])
        with self.assertRaises(TenantRequired):
            with self.db.tenant(self.org_b, SessionGrant(session_hash=self.session_a, org_id=self.org_b)):
                pass
        with self.assertRaises(TenantRequired):  # a grant for one organization used for another
            with self.db.tenant(self.org_b, SessionGrant(session_hash=self.session_b, org_id=self.org_a)):
                pass
        with self.assertRaises(TenantRequired):
            with self.db.tenant(self.org_a, str(uuid.uuid4())):  # a bare capability id is not a grant
                pass

    def test_application_role_cannot_reach_capability_storage_or_issuers(self):
        with self.raw_app() as (_conn, cur, pid, xid):
            for sql, args in (
                ("SELECT * FROM auth_tenant_contexts", ()),
                ("INSERT INTO auth_tenant_contexts(context_id,org_id,user_id,session_hash,bound_pid,bound_xid,"
                 "expires_at) VALUES (gen_random_uuid(),%s,%s,%s,%s,%s::xid8,now())",
                 (self.org_b, self.user_b, self.session_b, pid, xid)),
                ("UPDATE auth_tenant_contexts SET consumed_at=now()", ()),
                ("SELECT auth_issue_tenant_context(%s,%s,%s,%s::xid8)", (self.session_b, self.org_b, pid, xid)),
                ("SELECT worker_issue_tenant_context(%s,%s,%s::xid8)", (uuid.uuid4(), pid, xid)),
                ("SELECT auth_bound_backend_ok(%s,%s::xid8)", (pid, xid)),
                ("SELECT app_membership(%s,%s)", (self.user_b, self.org_b)),
                ("SELECT app_is_platform_admin(%s)", (self.user_b,)),
                ("SET ROLE jobsearch_auth_owner", ()),
                ("SET ROLE jobsearch_worker_login", ()),
            ):
                with self.subTest(sql=sql):
                    self.assertTrue(self.denied(cur, sql, args))
            self.assertEqual(self.visible(cur), [])


class DevelopmentIssuerTests(CapabilityTest):
    """H-2: no session-less tenant capability exists in any environment."""

    def test_no_role_can_create_a_session_less_context(self):
        for dsn in (self.auth_dsn, self.worker_dsn, self.app_dsn):
            conn = psycopg.connect(dsn)
            self.addCleanup(conn.close)
            with self.subTest(login=dsn.rsplit("user=", 1)[1]), conn.cursor() as cur:
                cur.execute("SAVEPOINT p")
                with self.assertRaises(psycopg.errors.UndefinedFunction):
                    cur.execute("SELECT auth_issue_dev_tenant_context(%s,%s)", (self.user_b, self.org_b))
                cur.execute("ROLLBACK TO SAVEPOINT p")
                with self.assertRaises(psycopg.errors.UndefinedFunction):
                    cur.execute("SELECT auth_issue_tenant_context(%s,%s)", (self.session_b, self.org_b))
                conn.rollback()
        # Even the schema owner cannot store a user context without a session.
        with self.raw_app() as (_conn, _cur, pid, xid), self.assertRaises(psycopg.errors.CheckViolation):
            with self.db.owner() as owner:
                if NEON:  # a non-superuser owner first takes the role it administers (rolled back below)
                    owner.execute("GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
                owner.execute("""INSERT INTO auth_tenant_contexts(context_id,org_id,user_id,bound_pid,bound_xid,
                                 expires_at) VALUES (gen_random_uuid(),%s,%s,%s,%s::xid8,now()+interval '1 minute')""",
                              (self.org_b, self.user_b, pid, xid))

    def test_auth_login_needs_a_live_session(self):
        session = self.new_session(self.user_b)
        with self.db.owner() as owner:
            owner.execute("UPDATE auth_sessions SET expires_at=now()-interval '1 second' WHERE token_hash=%s", (session,))
        with self.raw_app() as (_conn, _cur, pid, xid):
            self.assertIsNone(self.issue(session, self.org_b, pid, xid))


class WorkerIdentityTests(CapabilityTest):
    """H-1: the worker login can claim jobs and enter a leased job's tenant, nothing else."""

    def test_worker_login_has_no_authentication_or_tenant_powers(self):
        conn = psycopg.connect(self.worker_dsn)
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute("SELECT session_user")
        self.assertEqual(cur.fetchone()[0], "jobsearch_worker_login")
        for sql, args in (
            ("SELECT auth_create_session(%s,%s,%s,now()+interval '1 hour')", (self.user_b, digest(), digest())),
            ("SELECT auth_set_account_status(%s,%s,'disabled')", (self.user_a, self.user_b)),
            ("SELECT auth_set_org_role(%s,%s,%s,'organization_admin')", (self.user_b, self.org_b, self.user_b)),
            ("SELECT * FROM auth_oidc_identity('https://x.example.test','s','w@example.test','W')", ()),
            ("SELECT auth_session_user(%s)", (self.session_b,)),
            ("SELECT * FROM auth_lookup('a@example.test')", ()),
            ("SELECT auth_issue_tenant_context(%s,%s,1,'1'::xid8)", (self.session_b, self.org_b)),
            ("SELECT app_enter_tenant(gen_random_uuid())", ()),
            ("SELECT app_membership(%s,%s)", (self.user_b, self.org_b)),
            ("SELECT * FROM users", ()), ("SELECT * FROM user_credentials", ()),
            ("SELECT * FROM auth_sessions", ()), ("SELECT * FROM oidc_identities", ()),
            ("SELECT * FROM auth_tenant_contexts", ()), ("SELECT * FROM background_jobs", ()),
            ("SELECT * FROM candidate_profiles", ()), ("UPDATE background_jobs SET attempts=0", ()),
            ("SET ROLE jobsearch_auth_login", ()), ("SET ROLE jobsearch_auth_owner", ()),
            ("SET ROLE jobsearch_app", ()),
        ):
            with self.subTest(sql=sql):
                self.assertTrue(self.denied(cur, sql, args), sql)
        conn.rollback()
        cur.execute("""SELECT rolsuper, rolbypassrls, rolinherit, rolcreaterole, rolcreatedb,
                              (SELECT count(*) FROM pg_auth_members WHERE member = r.oid)
                         FROM pg_roles r WHERE rolname = 'jobsearch_worker_login'""")
        self.assertEqual(cur.fetchone(), (False, False, False, False, False, 0))

    def test_worker_processes_a_job_end_to_end(self):
        self.drain()
        job = self.enqueue(self.org_a, payload={"raw_text": "Synthetic posting text for a worker test.",
                                                "title": "Synthetic Role", "company": "Synthetic Co"})
        done = Worker(self.new_worker_db()).run_once()
        self.assertEqual((done["job_id"], done["status"]), (job, "succeeded"), done)
        with self.db.owner() as cur:
            cur.execute("SELECT status FROM background_jobs WHERE id=%s", (job,))
            self.assertEqual(cur.fetchone()["status"], "succeeded")
            cur.execute("SELECT count(*) AS n FROM audit_events WHERE org_id=%s AND action='job.succeeded'"
                        " AND target_id=%s", (self.org_a, job))
            self.assertEqual(cur.fetchone()["n"], 1)

    def test_worker_lease_key_never_appears_in_sql_text(self):
        self.drain()
        self.enqueue(self.org_a)
        wdb = self.new_worker_db()
        claimed = jobs.claim(wdb, worker="key-check")
        self.assertIsNotNone(claimed)
        with wdb.worker() as cur:
            cur.execute("SELECT current_setting('jobsearch.worker_lease_key') AS k, pg_backend_pid() AS pid")
            row = cur.fetchone()
        spy = psycopg.connect(self.worker_dsn)
        self.addCleanup(spy.close)
        with spy.cursor() as cur:
            cur.execute("SELECT coalesce(string_agg(query, ' '), '') FROM pg_stat_activity WHERE pid=%s", (row["pid"],))
            self.assertNotIn(row["k"], cur.fetchone()[0])
            cur.execute("SELECT current_setting('jobsearch.worker_lease_key', true)")
            self.assertIn(cur.fetchone()[0], (None, ""))  # per backend: never shared


class LeasedJobTest(CapabilityTest):
    """Fixture: worker w1 holds a live lease on one job of organization B."""

    def setUp(self):
        self.drain()
        self.job = self.enqueue(self.org_b)
        self.w1 = self.new_worker_db()
        claimed = jobs.claim(self.w1, worker="w1", lease_seconds=300)
        self.assertEqual(claimed["job_id"], self.job)
        self.grant = WorkerGrant(job_id=self.job, worker="w1")

    def set_job(self, sql):
        with self.db.owner() as cur:
            cur.execute(sql + " WHERE id=%s", (self.job,))


class WorkerLeaseTests(LeasedJobTest):
    """M-1: worker access exists only while this worker's lease on that job is live."""

    def test_active_lease_works_and_is_scoped_to_its_organization(self):
        with self.w1.tenant(self.org_b, self.grant) as cur:
            self.assertEqual(self.visible(cur), ["B-row"])
        with self.assertRaises(TenantRequired):
            with self.w1.tenant(self.org_a, self.grant):
                pass

    def test_completed_failed_and_expired_leases_fail(self):
        for label, sql in (("completed", "UPDATE background_jobs SET status='succeeded'"),
                           ("failed", "UPDATE background_jobs SET status='failed'"),
                           ("expired", "UPDATE background_jobs SET status='running', "
                                       "locked_until=now()-interval '1 second'")):
            with self.subTest(label):
                self.set_job(sql)
                with self.assertRaises(TenantRequired):
                    with self.w1.tenant(self.org_b, self.grant):
                        pass
                self.set_job("UPDATE background_jobs SET status='running', locked_until=now()+interval '5 minutes'")

    def test_open_worker_transaction_loses_access_when_the_lease_ends(self):
        with self.w1.tenant(self.org_b, self.grant) as cur:
            self.assertEqual(self.visible(cur), ["B-row"])
            self.set_job("UPDATE background_jobs SET status='succeeded'")  # finished elsewhere
            self.assertEqual(self.visible(cur), [])
        self.set_job("UPDATE background_jobs SET status='running', locked_until=now()+interval '5 minutes'")
        with self.w1.tenant(self.org_b, self.grant) as cur:
            self.set_job("UPDATE background_jobs SET locked_until=now()-interval '1 second'")
            self.assertEqual(self.visible(cur), [])

    def test_the_lease_holder_can_finish_its_job_but_not_reuse_it_afterwards(self):
        with self.w1.tenant(self.org_b, self.grant) as cur:
            self.assertTrue(jobs.succeed(cur, self.job, worker="w1", result={"ok": True}))
            self.assertEqual(self.visible(cur), ["B-row"])  # same transaction may record the outcome
        with self.assertRaises(TenantRequired):
            with self.w1.tenant(self.org_b, self.grant):
                pass

    def test_reclaimed_lease_fails_for_the_old_worker(self):
        self.set_job("UPDATE background_jobs SET locked_until=now()-interval '1 second'")
        w2 = self.new_worker_db()
        again = jobs.claim(w2, worker="w2")
        self.assertEqual((again["job_id"], again["attempt"]), (self.job, 2))
        with self.assertRaises(TenantRequired):
            with self.w1.tenant(self.org_b, self.grant):
                pass
        with w2.tenant(self.org_b, WorkerGrant(job_id=self.job, worker="w2")) as cur:
            self.assertEqual(self.visible(cur), ["B-row"])

    def test_a_different_worker_cannot_use_the_lease_even_with_the_same_name(self):
        # The impostor is a real worker with its own live lease, so it has a lease key: only
        # the comparison of keys can refuse it, not the absence of one.
        impostor = self.new_worker_db()
        own = self.enqueue(self.org_b)
        self.assertEqual(jobs.claim(impostor, worker="w1")["job_id"], own)
        with impostor.tenant(self.org_b, WorkerGrant(job_id=own, worker="w1")) as cur:
            self.assertEqual(self.visible(cur), ["B-row"])
        with self.assertRaises(TenantRequired):
            with impostor.tenant(self.org_b, self.grant):  # same job id, same worker name
                pass
        # The impostor cannot overwrite the lease while it is live either.
        self.assertIsNone(jobs.claim(impostor, worker="w1"))
        with self.w1.tenant(self.org_b, self.grant) as cur:
            self.assertEqual(self.visible(cur), ["B-row"])

    def test_a_dropped_control_connection_cannot_resume_the_lease(self):
        self.w1._worker_conn.close()  # a reconnect is a new identity
        with self.assertRaises(TenantRequired):
            with self.w1.tenant(self.org_b, self.grant):
                pass


class JobUpdateTests(LeasedJobTest):
    """N-5: only the worker transaction holding a job may update it."""

    def test_user_transactions_cannot_change_their_own_jobs(self):
        grant = SessionGrant(session_hash=self.session_b, org_id=self.org_b)
        with self.db.tenant(self.org_b, grant) as cur:
            cur.execute("SELECT status FROM background_jobs WHERE id = %s", (self.job,))
            self.assertEqual(cur.fetchone()["status"], "running")  # readable
            for change in ("status = 'queued'", "locked_until = now()", "locked_by = 'x'", "payload = '{}'"):
                cur.execute(f"UPDATE background_jobs SET {change} WHERE id = %s", (self.job,))
                self.assertEqual(cur.rowcount, 0, change)

    def test_a_worker_updates_only_the_job_it_holds(self):
        other = self.enqueue(self.org_b)
        with self.w1.tenant(self.org_b, self.grant) as cur:
            cur.execute("UPDATE background_jobs SET status = 'dead' WHERE id = %s", (other,))
            self.assertEqual(cur.rowcount, 0)
            self.assertTrue(jobs.succeed(cur, self.job, worker="w1", result={}))


class BackendSignalTests(CapabilityTest):
    """N-4: a runtime login cannot cancel or disconnect other backends of the same login."""

    def test_runtime_logins_cannot_signal_backends(self):
        if NEON:
            self.neon_limitation_is_bounded_to_the_same_login()
            return
        for login in RUNTIME_LOGINS:
            victim, attacker = psycopg.connect(self.login(login)), psycopg.connect(self.login(login))
            self.addCleanup(victim.close)
            self.addCleanup(attacker.close)
            for fn in ("pg_terminate_backend", "pg_cancel_backend"):
                with self.subTest(login=login, fn=fn):
                    self.assertTrue(self.denied(attacker.cursor(), f"SELECT {fn}(%s)", (victim.info.backend_pid,)))
            with victim.cursor() as cur:
                cur.execute("SELECT 1")
                self.assertEqual(cur.fetchone()[0], 1)


    def neon_limitation_is_bounded_to_the_same_login(self):
        """Known limitation of the neon profile (migrations/neon/README.md): without a superuser
        EXECUTE on the signal functions stays with PUBLIC, so a login can still signal other
        backends of the same login. PostgreSQL itself still stops it from signalling any other
        login's backend, and the owner's backends."""
        for login in RUNTIME_LOGINS:
            for other in RUNTIME_LOGINS:
                victim, attacker = psycopg.connect(self.login(other)), psycopg.connect(self.login(login))
                self.addCleanup(victim.close)
                self.addCleanup(attacker.close)
                with self.subTest(login=login, victim=other):
                    if other == login:
                        with attacker.cursor() as cur:  # the limitation, stated as a fact
                            cur.execute("SELECT pg_cancel_backend(%s)", (victim.info.backend_pid,))
                            self.assertTrue(cur.fetchone()[0])
                        attacker.rollback()
                        continue
                    for fn in ("pg_terminate_backend", "pg_cancel_backend"):
                        self.assertTrue(self.denied(attacker.cursor(), f"SELECT {fn}(%s)", (victim.info.backend_pid,)))
                    with victim.cursor() as cur:
                        cur.execute("SELECT 1")
                        self.assertEqual(cur.fetchone()[0], 1)


class JobClaimTests(CapabilityTest):
    """M-2: only the worker login claims jobs; repeated claims cannot burn attempts."""

    def test_application_role_cannot_claim_or_tamper_with_leases(self):
        self.drain()
        job = self.enqueue(self.org_b)
        with self.raw_app() as (_conn, cur, pid, xid):
            self.assertTrue(self.denied(cur, "SELECT * FROM app_claim_job('x',60,ARRAY['ingest_posting'])",
                                        error=psycopg.errors.UndefinedFunction))
            self.assertTrue(self.denied(cur, "SELECT * FROM worker_claim_job('x',60,ARRAY['ingest_posting'])"))
        # Even with a legitimate capability for its own tenant, lease identity is out of reach.
        with self.raw_app() as (_conn, cur, pid, xid):
            cur.execute("SELECT app_enter_tenant(%s)", (str(self.issue(self.session_b, self.org_b, pid, xid)),))
            self.assertTrue(self.denied(cur, "SELECT lease_key_hash FROM background_jobs"))
            self.assertTrue(self.denied(cur, "UPDATE background_jobs SET lease_key_hash=NULL WHERE id=%s", (job,)))
            self.assertTrue(self.denied(cur, "UPDATE background_jobs SET attempts=0 WHERE id=%s", (job,)))
        with self.db.owner() as cur:
            cur.execute("SELECT status, attempts FROM background_jobs WHERE id=%s", (job,))
            self.assertEqual(cur.fetchone(), {"status": "queued", "attempts": 0})

    def test_authorized_worker_claims_and_repeated_claims_do_not_exhaust_attempts(self):
        self.drain()
        job = self.enqueue(self.org_b)
        w1, w2 = self.new_worker_db(), self.new_worker_db()
        self.assertEqual(jobs.claim(w1, worker="w1")["job_id"], job)
        for _ in range(10):
            self.assertIsNone(jobs.claim(w2, worker="w1"))  # impersonating the name changes nothing
            self.assertIsNone(jobs.claim(w1, worker="w1"))
        with self.db.owner() as cur:
            cur.execute("SELECT status, attempts, locked_by FROM background_jobs WHERE id=%s", (job,))
            self.assertEqual(cur.fetchone(), {"status": "running", "attempts": 1, "locked_by": "w1"})

    def test_auth_login_cannot_claim_jobs(self):
        with self.db.auth() as cur:
            self.assertTrue(self.denied(cur, "SELECT * FROM worker_claim_job('x',60,ARRAY['ingest_posting'])"))
            self.assertTrue(self.denied(cur, "SELECT worker_issue_tenant_context(gen_random_uuid(),1,'1'::xid8)"))


class SecurityDefinerAuditTests(CapabilityTest):
    """L-1: every SECURITY DEFINER function, not only auth_*, is owned, pinned and granted exactly."""

    EXPECTED = {
        "app_current_org": {"jobsearch_app"}, "app_enter_tenant": {"jobsearch_app"},
        "worker_claim_job": {"jobsearch_worker_login"}, "worker_issue_tenant_context": {"jobsearch_worker_login"},
        "auth_bound_backend_ok": set(), "auth_worker_key_hash": set(), "auth_prune_tenant_contexts": set(),
        "auth_invalidate_tenant_contexts": set(), "app_tenant_lock": {"jobsearch_app"},
        "app_holds_job": {"jobsearch_app"},
    }

    def test_every_security_definer_function(self):
        with self.db.owner() as cur:
            cur.execute("""SELECT n.nspname, p.proname, pg_get_userbyid(p.proowner) AS owner, p.proconfig,
                                  ARRAY(SELECT coalesce(pg_get_userbyid(a.grantee), 'PUBLIC')
                                          FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                                         WHERE a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner) AS grantees
                             FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                            WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema')""")
            rows = cur.fetchall()
        names = {r["proname"] for r in rows}
        for name in ("app_membership", "app_org_app_role", "app_is_platform_admin", "app_current_org"):
            self.assertIn(name, names)
        self.assertNotIn("app_claim_job", names)
        self.assertNotIn("auth_issue_dev_tenant_context", names)
        for r in rows:
            with self.subTest(function=r["proname"]):
                self.assertEqual(r["nspname"], "public")
                self.assertEqual(r["owner"], "jobsearch_auth_owner")
                self.assertIn("search_path=pg_catalog, public, pg_temp", r["proconfig"] or [])
                expected = self.EXPECTED.get(r["proname"], {"jobsearch_auth_login"})
                self.assertEqual(set(r["grantees"]), expected)


class RuntimeLoginTests(CapabilityTest):
    """L-2: runtime and startup checks of every login's identity, attributes and memberships."""

    def alter(self, sql):
        conn = psycopg.connect(self.dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.close()

    def test_attribute_changes_after_migration_fail_closed_at_runtime(self):
        grant = SessionGrant(session_hash=self.session_a, org_id=self.org_a)
        for attribute, undo in (("CREATEDB", "NOCREATEDB"), ("BYPASSRLS", "NOBYPASSRLS"), ("INHERIT", "NOINHERIT")):
            with self.subTest(attribute):
                self.alter(f"ALTER ROLE jobsearch_app_login {attribute}")
                try:
                    with self.assertRaisesRegex(LoginIdentityError, "unsafe role attributes"):
                        with self.db.tenant(self.org_a, grant):
                            pass
                finally:
                    self.alter(f"ALTER ROLE jobsearch_app_login {undo}")
        self.alter("CREATE ROLE phase3_extra_member NOLOGIN")
        try:
            self.alter("GRANT phase3_extra_member TO jobsearch_auth_login")
            with self.assertRaisesRegex(LoginIdentityError, "unexpected role memberships"):
                with self.db.auth():
                    pass
            self.alter("REVOKE phase3_extra_member FROM jobsearch_auth_login")
            self.alter("GRANT phase3_extra_member TO jobsearch_worker_login")
            with self.assertRaisesRegex(LoginIdentityError, "unexpected role memberships"):
                with self.db.worker():
                    pass
        finally:
            self.alter("REVOKE phase3_extra_member FROM jobsearch_auth_login")
            self.alter("REVOKE phase3_extra_member FROM jobsearch_worker_login")
            self.alter("DROP ROLE phase3_extra_member")
        with self.db.tenant(self.org_a, grant) as cur:
            self.assertEqual(self.visible(cur), ["A-row"])

    def test_startup_verifies_each_login_independently(self):
        for kwargs, expected in (
            ({"dsn": self.dsn}, "jobsearch_app_login"),
            ({"dsn": self.app_dsn, "auth_dsn": self.app_dsn}, "jobsearch_auth_login"),
            ({"dsn": self.app_dsn, "auth_dsn": self.dsn}, "jobsearch_auth_login"),
            ({"dsn": self.app_dsn, "worker_dsn": self.auth_dsn}, "jobsearch_worker_login"),
            ({"dsn": self.app_dsn, "worker_dsn": self.dsn}, "jobsearch_worker_login"),
        ):
            with self.subTest(expected=expected, kwargs=sorted(kwargs)):
                dsn = kwargs.pop("dsn")
                with self.assertRaisesRegex(LoginIdentityError, f"must authenticate as {expected}"):
                    Database(dsn, verify_logins=True, **kwargs)

    def test_reset_role_and_set_role_cannot_escape(self):
        with self.db.app() as cur:
            cur.execute("RESET ROLE")
            cur.execute("SELECT session_user AS s, current_user AS c")
            self.assertEqual(cur.fetchone(), {"s": "jobsearch_app_login", "c": "jobsearch_app_login"})
            self.assertTrue(self.denied(cur, "SELECT count(*) FROM candidate_profiles"))
            for role in ("jobsearch_auth_login", "jobsearch_auth_owner", "jobsearch_worker_login", "postgres"):
                self.assertTrue(self.denied(cur, f"SET ROLE {role}"))


class EnvironmentTests(CapabilityTest):
    """L-3: no silent development default; registration and cookies follow the explicit environment."""

    def test_backend_env_must_be_explicit(self):
        for env in ({}, {"BACKEND_ENV": ""}, {"BACKEND_ENV": "prod"}, {"BACKEND_ENV": "staging"}):
            with self.subTest(env=env), self.assertRaises(EnvironmentNotSet):
                backend_environment(env)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(EnvironmentNotSet):
                create_app(self.db)
            with self.assertRaises(EnvironmentNotSet):
                api_module._from_environment()
            with self.assertRaises(EnvironmentNotSet):
                worker_main(["--once"])

    def test_worker_refuses_to_start_without_its_own_login(self):
        env = {"BACKEND_ENV": "production", "APP_DATABASE_URL": self.app_dsn, "AUTH_DATABASE_URL": self.auth_dsn,
               "BACKEND_DB_PROFILE": migrate.profile_name()}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(worker_main(["--once"]), 2)  # WORKER_DATABASE_URL is required
        env["WORKER_DATABASE_URL"] = self.auth_dsn  # the trusted auth login is refused
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(LoginIdentityError, "must authenticate as jobsearch_worker_login"):
                worker_main(["--once"])

    def test_registration_needs_a_local_environment_and_an_explicit_opt_in(self):
        body = {"email": f"r-{uuid.uuid4()}@example.test", "display_name": "Synthetic", "password": "synthetic-password-123"}
        # Production without a mailer and a public URL keeps registration off (503).
        for environment, flag, expected in (("development", None, 503), ("test", False, 503),
                                            ("production", True, 503), ("development", True, 202)):
            with self.subTest(environment=environment, flag=flag):
                with patch.dict(os.environ, {"BACKEND_PASSWORD_REGISTRATION": "0"}):
                    api = TestClient(create_app(self.db, authenticator=SessionAuthenticator(), environment=environment,
                                                password_registration=flag), raise_server_exceptions=False)
                    body["email"] = f"r-{uuid.uuid4()}@example.test"
                    self.assertEqual(api.post("/api/v1/auth/register", json=body).status_code, expected)
        env = {"BACKEND_ENV": "production", "BACKEND_PASSWORD_REGISTRATION": "1", "BACKEND_RATE_LIMIT_SECRET": "x" * 40,
               "APP_DATABASE_URL": "unused", "AUTH_DATABASE_URL": "unused"}
        with patch.dict(os.environ, env, clear=True), patch("backend.app.db.Database", return_value=object()):
            with self.assertRaisesRegex(RuntimeError, "needs email delivery"):
                api_module._from_environment()


RUNTIME_LOGINS = ("jobsearch_app_login", "jobsearch_auth_login", "jobsearch_worker_login")


class QueryTextExposureTests(CapabilityTest):
    """N-1: no runtime login can read another backend's SQL text, and with it tenant data."""

    def test_tenant_data_is_not_visible_to_other_app_backends(self):
        secret = f"SYNTHETIC-SECRET-{uuid.uuid4().hex}"
        spy = psycopg.connect(self.app_dsn)
        spy.autocommit = True
        self.addCleanup(spy.close)
        scur = spy.cursor(row_factory=dict_row)
        with self.db.tenant(self.org_b, SessionGrant(session_hash=self.session_b, org_id=self.org_b)) as cur:
            cur.execute("SELECT pg_backend_pid() AS pid")
            pid = cur.fetchone()["pid"]
            cur.execute("""INSERT INTO candidate_profiles(org_id,display_name,data,is_synthetic)
                           VALUES (%s,%s,%s::jsonb,true)""",
                        (self.org_b, "B-secret", Jsonb({"phone": secret})))
            # The victim transaction is open and idle with the INSERT as its last statement:
            # before 0008 that text, with the secret inlined, stayed in pg_stat_activity.query.
            scur.execute("SELECT pid, usename, query FROM pg_stat_activity WHERE pid <> pg_backend_pid()")
            rows = scur.fetchall()
            self.assertIn((pid, "jobsearch_app_login"), [(r["pid"], r["usename"]) for r in rows])
            for r in rows:
                self.assertNotIn(secret, r["query"] or "")
            cur.execute("DELETE FROM candidate_profiles WHERE display_name = 'B-secret'")

    def test_query_text_shows_placeholders_not_values(self):
        """The driver keeps parameter values out of the SQL text on every profile; on the neon
        profile, where track_activities stays on, that is what protects tenant data."""
        secret = f"SYNTHETIC-SECRET-{uuid.uuid4().hex}"
        spy = psycopg.connect(self.app_dsn)
        spy.autocommit = True
        self.addCleanup(spy.close)
        with self.db.tenant(self.org_b, SessionGrant(session_hash=self.session_b, org_id=self.org_b)) as cur:
            cur.execute("SELECT pg_backend_pid() AS pid, %s::text AS echoed", (secret,))
            row = cur.fetchone()
            self.assertEqual(row["echoed"], secret)
            with spy.cursor() as scur:
                scur.execute("SELECT query FROM pg_stat_activity WHERE pid = %s", (row["pid"],))
                query = scur.fetchone()[0] or ""
            self.assertNotIn(secret, query)
            if NEON:  # tracking is on and readable by the same login: the text is there, the value is not
                self.assertIn("$1::text", query)

    def test_no_runtime_login_can_turn_query_tracking_back_on(self):
        if NEON:
            self.skipTest("neon profile: track_activities=off cannot be set without a superuser; "
                          "test_query_text_shows_placeholders_not_values covers the replacement")
        for login in RUNTIME_LOGINS:
            with self.subTest(login=login):
                conn = psycopg.connect(self.login(login))
                conn.autocommit = True
                self.addCleanup(conn.close)
                cur = conn.cursor()
                cur.execute("SELECT current_setting('track_activities')")
                self.assertEqual(cur.fetchone()[0], "off")
                for sql in ("SET track_activities = on",
                            f"ALTER ROLE {login} RESET track_activities",
                            f"ALTER ROLE {login} SET track_activities = on"):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=sql):
                        cur.execute(sql)


class RoleSettingTamperTests(CapabilityTest):
    """N-2: a login that changes its own role-level defaults is refused, not obeyed."""

    TAMPER = {"jobsearch_app_login": "default_transaction_read_only = on",
              "jobsearch_auth_login": "search_path = pg_temp, public",
              "jobsearch_worker_login": "work_mem = '1MB'"}

    def tamper(self, login):
        """The login changes its own default, as a compromised process could."""
        conn = psycopg.connect(self.login(login))
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"ALTER ROLE {login} SET {self.TAMPER[login]}")
        conn.close()
        self.addCleanup(self.restore, login)

    def restore(self, login):
        conn = psycopg.connect(self.dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"ALTER ROLE {login} RESET {self.TAMPER[login].split(' =')[0]}")
        conn.close()

    def open(self, db, login):
        if login == "jobsearch_app_login":
            return db.tenant(self.org_a, SessionGrant(session_hash=self.session_a, org_id=self.org_a))
        return db.auth() if login == "jobsearch_auth_login" else db.worker()

    def database(self):
        db = Database(self.app_dsn, auth_dsn=self.auth_dsn, worker_dsn=self.worker_dsn, maxconn=4)
        self.addCleanup(db.close)
        return db

    def test_self_set_role_defaults_fail_closed(self):
        for login in RUNTIME_LOGINS:
            with self.subTest(login=login):
                self.tamper(login)
                # Already-open connections notice the catalog change ...
                with self.assertRaisesRegex(LoginIdentityError, f"{login} has unexpected role settings"):
                    with self.open(self.db, login):
                        pass
                # ... and startup refuses to run under it.
                with self.assertRaisesRegex(LoginIdentityError, "unexpected role settings"):
                    Database(self.app_dsn, auth_dsn=self.auth_dsn, worker_dsn=self.worker_dsn, verify_logins=True)
                # A session opened while tampered is refused after the catalog is repaired,
                # and discarded: the next use reconnects cleanly.
                stale = self.database()
                if login == "jobsearch_worker_login":
                    stale._worker_conn = psycopg.connect(self.worker_dsn)
                self.restore(login)
                with self.assertRaisesRegex(LoginIdentityError, f"{login} has unexpected role settings"):
                    with self.open(stale, login):
                        pass
                with self.open(stale, login):
                    pass
                with self.open(self.db, login):
                    pass
        with self.open(self.database(), "jobsearch_app_login") as cur:
            self.assertEqual(self.visible(cur), ["A-row"])


class TenantLockTests(CapabilityTest):
    """N-3: no login can take another tenant's lock; tenant locks are bounded."""

    def test_runtime_roles_cannot_take_advisory_locks(self):
        if NEON:
            self.neon_advisory_locks_block_nothing()
            return
        with self.db.owner() as cur:
            cur.execute("""SELECT r.rolname, p.oid::regprocedure::text AS fn FROM pg_proc p CROSS JOIN pg_roles r
                            WHERE p.pronamespace = 'pg_catalog'::regnamespace
                              AND p.proname LIKE 'pg\\_%advisory\\_%' ESCAPE '\\'
                              AND r.rolname IN ('jobsearch_app','jobsearch_app_login','jobsearch_auth_login',
                                                'jobsearch_worker_login')
                              AND has_function_privilege(r.oid, p.oid, 'EXECUTE')""")
            self.assertEqual(cur.fetchall(), [])
        key = f"audit:{self.org_b}"
        for login in RUNTIME_LOGINS:
            with self.subTest(login=login):
                conn = psycopg.connect(self.login(login))
                self.addCleanup(conn.close)
                cur = conn.cursor()
                for sql in ("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                            "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))"):
                    self.assertTrue(self.denied(cur, sql, (key,)))
        with self.db.tenant(self.org_a, SessionGrant(session_hash=self.session_a, org_id=self.org_a)) as cur:
            self.assertTrue(self.denied(cur, "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (key,)))

    def neon_advisory_locks_block_nothing(self):
        """neon profile: runtime logins keep EXECUTE on the advisory-lock functions (no superuser
        can revoke it), so tenant and rate-limit locks are row locks instead. An attacker holding
        every advisory key the standard profile used blocks neither of them."""
        attacker = psycopg.connect(self.app_dsn)
        attacker.autocommit = True
        self.addCleanup(attacker.close)
        bucket = digest()
        with attacker.cursor() as cur:
            for scope in ("audit", "budget"):
                cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"{scope}:{self.org_b}",))
            cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"evaluate:{self.org_b}:k",))
            cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (bucket,))
        with self.db.tenant(self.org_b, SessionGrant(session_hash=self.session_b, org_id=self.org_b)) as b:
            b.execute("SET LOCAL lock_timeout = '1ms'")
            for scope, key in (("audit", None), ("budget", None), ("evaluate", "k")):
                b.execute("SELECT app_tenant_lock(%s, %s)", (scope, key))
        with self.db.auth() as cur:
            cur.execute("SET LOCAL lock_timeout = '1ms'")
            cur.execute("SELECT auth_rate_limit(%s, 5, 60) AS ok", (bucket,))
            self.assertTrue(cur.fetchone()["ok"])
        with self.db.owner() as cur:  # nothing outside pg_catalog calls an advisory-lock function
            cur.execute(r"""SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                             WHERE n.nspname NOT IN ('pg_catalog','information_schema')
                               AND p.prosrc ~* '\mpg_(try_)?advisory_[a-z_]*\s*\('""")
            self.assertEqual(cur.fetchall(), [])
        for table in ("tenant_locks", "auth_rate_limit_buckets"):
            for login in RUNTIME_LOGINS:
                with self.subTest(table=table, login=login):
                    conn = psycopg.connect(self.login(login))
                    self.addCleanup(conn.close)
                    self.assertTrue(self.denied(conn.cursor(), f"SELECT count(*) FROM {table}"))

    def test_rate_limit_serializes_per_bucket(self):
        """Two callers for one bucket take turns (the lock), callers for another bucket do not wait."""
        bucket, other = digest(), digest()
        first = Database(self.app_dsn, auth_dsn=self.auth_dsn, maxconn=2)
        self.addCleanup(first.close)
        with first.auth() as holder:
            holder.execute("SELECT auth_rate_limit(%s, 5, 60)", (bucket,))
            with self.db.auth() as cur:
                cur.execute("SET LOCAL lock_timeout = '200ms'")
                cur.execute("SELECT auth_rate_limit(%s, 5, 60) AS ok", (other,))
                self.assertTrue(cur.fetchone()["ok"])
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                with self.db.auth() as cur:
                    cur.execute("SET LOCAL lock_timeout = '200ms'")
                    cur.execute("SELECT auth_rate_limit(%s, 5, 60)", (bucket,))

    def test_tenant_lock_needs_a_tenant_and_stays_inside_it(self):
        with self.raw_app() as (conn, cur, _pid, _xid):
            self.assertTrue(self.denied(cur, "SELECT app_tenant_lock('audit')"))
        grant_a = SessionGrant(session_hash=self.session_a, org_id=self.org_a)
        grant_b = SessionGrant(session_hash=self.session_b, org_id=self.org_b)
        with self.db.tenant(self.org_a, grant_a) as a:
            for args in (("other", None), ("evaluate", None), ("audit", "k")):
                self.assertTrue(self.denied(a, "SELECT app_tenant_lock(%s, %s)", args,
                                            error=psycopg.errors.InvalidParameterValue))
            for scope, key in (("audit", None), ("budget", None), ("evaluate", "k")):
                a.execute("SELECT app_tenant_lock(%s, %s)", (scope, key))
            # A holds every lock it can name; B's are untouched and free at once.
            with self.db.tenant(self.org_b, grant_b) as b:
                b.execute("SET LOCAL lock_timeout = '1ms'")
                for scope, key in (("audit", None), ("budget", None), ("evaluate", "k")):
                    b.execute("SELECT app_tenant_lock(%s, %s)", (scope, key))
            # Within one tenant the wait is bounded by the function's own lock_timeout.
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                with self.db.tenant(self.org_a, grant_a) as again:
                    again.execute("SET LOCAL statement_timeout = '20s'")  # fail, never hang, if it regresses
                    again.execute("SELECT app_tenant_lock('audit')")

    def test_auth_rate_limit_still_serializes_through_its_owner(self):
        with self.db.auth() as cur:
            cur.execute("SELECT auth_rate_limit(%s, 1, 60) AS ok", (digest(),))
            self.assertTrue(cur.fetchone()["ok"])


class MigrationUpgradeTests(CapabilityTest):
    """0007 upgrades a 0006 database, discards bearer capabilities and refuses unsafe roles."""

    def migrate_to(self, version: int) -> psycopg.Connection:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        for item in migrate.discover(profile=migrate.profile_name()):
            if item.version <= version:
                shutil.copy(migrate.MIGRATIONS / item.path.name, folder / item.path.name)
                if item.variant:
                    (folder / item.variant).mkdir(exist_ok=True)
                    shutil.copy(item.path, folder / item.variant / item.path.name)
        conn = psycopg.connect(self.pg.create_database(f"up{uuid.uuid4().hex[:8]}"))
        self.addCleanup(conn.close)
        migrate.migrate(conn, folder)
        return conn

    def test_upgrade_from_0006_discards_bearer_capabilities(self):
        conn = self.migrate_to(6)
        cur = conn.cursor()
        cur.execute("INSERT INTO organizations(name) VALUES ('Upgrade') RETURNING id")
        org = cur.fetchone()[0]
        cur.execute("INSERT INTO users(email,status) VALUES (%s,'active') RETURNING id", (f"u-{uuid.uuid4()}@example.test",))
        user = cur.fetchone()[0]
        cur.execute("INSERT INTO organization_members(org_id,user_id,role) VALUES (%s,%s,'owner')", (org, user))
        session = digest()
        cur.execute("INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at) VALUES (%s,%s,%s,now()+interval '1 hour')",
                    (session, user, digest()))
        if NEON:  # the non-superuser owner takes the role it administers, only for this call
            cur.execute("GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
        cur.execute("SELECT auth_issue_tenant_context(%s,%s)", (session, org))
        bearer = cur.fetchone()[0]
        if NEON:
            cur.execute("REVOKE jobsearch_auth_owner FROM CURRENT_USER")
        cur.execute("INSERT INTO background_jobs(org_id,kind,idempotency_key,max_attempts,status,locked_by,locked_until)"
                    " VALUES (%s,'ingest_posting','k',3,'running','legacy-worker',now()+interval '1 hour')", (org,))
        conn.commit()
        self.assertEqual(migrate.migrate(conn), applied_names(7, 8, 9, 10, 11))
        if NEON:  # the table belongs to jobsearch_auth_owner, which a Neon owner must take first
            cur.execute("GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE")
        cur.execute("SELECT count(*) FROM auth_tenant_contexts")
        self.assertEqual(cur.fetchone()[0], 0)
        if NEON:
            cur.execute("REVOKE jobsearch_auth_owner FROM CURRENT_USER")
        cur.execute("SELECT lease_key_hash FROM background_jobs")
        self.assertIsNone(cur.fetchone()[0])  # a pre-upgrade lease cannot be entered; it expires and retries
        app = psycopg.connect(conn.info.dsn.replace("user=postgres", "user=jobsearch_app_login"))
        self.addCleanup(app.close)
        with app.cursor() as acur:
            acur.execute("SET LOCAL ROLE jobsearch_app")
            acur.execute("SELECT set_config('app.tenant_context', %s, true)", (str(bearer),))
            acur.execute("SELECT pg_current_xact_id()")
            acur.execute("SELECT app_enter_tenant(%s), app_current_org()", (bearer,))
            self.assertEqual(acur.fetchone(), (None, None))

    def test_0008_refuses_role_defaults_a_login_set_itself(self):
        conn = self.migrate_to(7)
        worker = psycopg.connect(self.worker_dsn)
        worker.autocommit = True
        with worker.cursor() as cur:
            cur.execute("ALTER ROLE jobsearch_worker_login SET work_mem = '1MB'")
        worker.close()
        admin = psycopg.connect(self.dsn)
        admin.autocommit = True
        self.addCleanup(admin.close)
        try:
            with self.assertRaisesRegex(migrate.MigrationError, "jobsearch_worker_login has role-level settings"
                                        if NEON else "jobsearch_worker_login has unexpected role settings"):
                migrate.migrate(conn)
        finally:
            with admin.cursor() as cur:
                cur.execute("ALTER ROLE jobsearch_worker_login RESET work_mem")
        self.assertEqual(migrate.migrate(conn), applied_names(8, 9, 10, 11))
        with admin.cursor() as cur:
            cur.execute("SELECT setconfig FROM pg_db_role_setting WHERE setrole = 'jobsearch_worker_login'::regrole")
            self.assertEqual(cur.fetchall(), [] if NEON else [(["track_activities=off"],)])

    def test_unsafe_worker_login_is_refused(self):
        conn = self.migrate_to(6)
        admin = psycopg.connect(self.dsn)
        admin.autocommit = True
        self.addCleanup(admin.close)
        with admin.cursor() as cur:
            cur.execute("ALTER ROLE jobsearch_worker_login BYPASSRLS")
        try:
            with self.assertRaisesRegex(migrate.MigrationError, "jobsearch_worker_login has unsafe attributes"):
                migrate.migrate(conn)
        finally:
            with admin.cursor() as cur:
                cur.execute("ALTER ROLE jobsearch_worker_login NOBYPASSRLS")
        self.assertEqual(migrate.migrate(conn), applied_names(7, 8, 9, 10, 11))


if __name__ == "__main__":
    unittest.main()
