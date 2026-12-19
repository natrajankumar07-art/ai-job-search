"""Phase 2.3 backend: migrations, tenant isolation, API, background jobs, audit, usage.

Runs against a throwaway PostgreSQL (backend/db/ephemeral.py: a temporary cluster on a
Unix socket, no network) with synthetic data only. The AI provider is a
RecordedProvider or a fake client: no Anthropic API call is ever made.

Skipped when psycopg, starlette or the PostgreSQL server binaries are not installed,
unless BACKEND_PLATFORM_TESTS_REQUIRED=1 (set in CI): then a missing dependency is an
error, so a broken CI setup cannot pass by skipping every test.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
import hashlib
import itertools
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

try:
    import psycopg
    import psycopg.errors
    import psycopg.errors
    from starlette.testclient import TestClient

    from backend.db import ephemeral
    DEPS = ephemeral.available()
except ImportError:
    DEPS = False

if not DEPS and os.environ.get("BACKEND_PLATFORM_TESTS_REQUIRED") == "1":
    raise RuntimeError("BACKEND_PLATFORM_TESTS_REQUIRED=1 but psycopg, starlette or the PostgreSQL "
                       "server binaries (initdb, pg_ctl) are missing")

if DEPS:
    from backend.ai_core.provider import AnthropicProvider, RecordedProvider
    from backend.api.app import create_app
    from backend.api.auth import AuthConfigError, DevHeaderAuthenticator
    from backend.app import audit, jobs, provisioning, repositories as repo, services, usage
    from backend.app.db import Database
    from backend.app.worker import Worker
    from backend.db import migrate
    import test_backend_ai_core as core

CASE_DIR = REPO / "backend" / "evals" / "cases" / "meridian_ai_strategy_manager"
PROFILE = json.loads((REPO / "backend" / "evals" / "profiles" / "alex_morgan.json").read_text())["profile"]
POSTING = (CASE_DIR / "posting.md").read_text(encoding="utf-8")
FLAGGED_HTML = (REPO / "backend" / "evals" / "cases" / "hidden_injection_held" / "posting.html").read_text()
PG = None
_db_names = itertools.count(1)


def setUpModule():
    global PG
    if DEPS:
        PG = ephemeral.EphemeralPostgres().start()


def tearDownModule():
    if PG is not None:
        PG.stop()


def profile_migrations():
    """The migrations of the profile under test (BACKEND_DB_PROFILE), variants included."""
    return migrate.discover(profile=migrate.profile_name())


def copy_migrations(folder: Path, keep=lambda m: True) -> None:
    """Copy the profile's migrations to folder, each variant into folder/<profile>/."""
    for m in profile_migrations():
        if keep(m):
            shutil.copy(migrate.MIGRATIONS / m.path.name, folder / m.path.name)  # the original
            if m.variant:
                (folder / m.variant).mkdir(exist_ok=True)
                shutil.copy(m.path, folder / m.variant / m.path.name)


def applied_names(*versions: int) -> list[str]:
    return [f"{m.version:04d}_{m.recorded_name}" for m in profile_migrations()
            if not versions or m.version in versions]


def fresh_database(migrated: bool = True) -> str:
    dsn = PG.create_database(f"t{next(_db_names)}")
    if migrated:
        conn = psycopg.connect(dsn)
        migrate.migrate(conn)
        conn.close()
    return dsn


@unittest.skipUnless(DEPS, "needs psycopg, starlette and PostgreSQL server binaries")
class PlatformTest(unittest.TestCase):
    """A fresh migrated database per test class, with two synthetic organizations."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = fresh_database()
        cls.db = Database(cls.dsn.replace("user=postgres", "user=jobsearch_app_login"),
                          auth_dsn=cls.dsn.replace("user=postgres", "user=jobsearch_auth_login"),
                          worker_dsn=cls.dsn.replace("user=postgres", "user=jobsearch_worker_login"),
                          owner_dsn=cls.dsn, maxconn=8, verify_logins=True)
        with cls.db.owner() as cur:
            cls.org_a = provisioning.create_organization(cur, name="Synthetic Org A")["id"]
            cls.org_b = provisioning.create_organization(cur, name="Synthetic Org B")["id"]
            cls.owner_a = provisioning.create_user(cur, email=f"a-{uuid.uuid4()}@example.test")["id"]
            cls.viewer_a = provisioning.create_user(cur, email=f"va-{uuid.uuid4()}@example.test")["id"]
            cls.owner_b = provisioning.create_user(cur, email=f"b-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=cls.org_a, user_id=cls.owner_a, role="owner")
            provisioning.add_member(cur, org_id=cls.org_a, user_id=cls.viewer_a, role="viewer")
            provisioning.add_member(cur, org_id=cls.org_b, user_id=cls.owner_b, role="owner")
        cls.api = TestClient(create_app(cls.db, environment="test", authenticator=DevHeaderAuthenticator(
            environ={"BACKEND_DEV_AUTH": "1", "BACKEND_ENV": "test"})), raise_server_exceptions=False)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def h(self, user=None, org=None) -> dict:
        return {"x-dev-user-id": str(user or self.owner_a), "x-organization-id": str(org or self.org_a)}

    def hb(self) -> dict:
        return self.h(self.owner_b, self.org_b)

    @contextmanager
    def tenant(self, org_id):
        from backend.app.db import _uuid
        org_id = _uuid(org_id)
        with self.db.owner() as cur:
            cur.execute("""SELECT m.user_id FROM organization_members m
                           JOIN users u ON u.id=m.user_id AND u.status='active'
                           JOIN organizations o ON o.id=m.org_id AND o.status='active'
                           WHERE m.org_id=%s ORDER BY m.created_at LIMIT 1""", (org_id,))
            row = cur.fetchone()
        if row is None:
            from backend.app.db import TenantRequired
            raise TenantRequired("no active synthetic test member for organization")
        # A real (synthetic) authentication session: there is no session-less capability.
        from backend.app.db import SessionGrant
        session_hash = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        with self.db.owner() as cur:
            cur.execute("""INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at)
                           VALUES (%s,%s,%s,now()+interval '1 hour')""",
                        (session_hash, row["user_id"], hashlib.sha256(uuid.uuid4().bytes).hexdigest()))
        with self.db.tenant(org_id, SessionGrant(session_hash=session_hash, org_id=uuid.UUID(org_id))) as cur:
            yield cur

    def profile(self, headers=None, name="Alex Morgan (synthetic)") -> str:
        r = self.api.post("/api/v1/candidate-profiles", headers=headers or self.h(),
                          json={"display_name": name, "data": PROFILE, "is_synthetic": True})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def posting(self, headers=None, text=POSTING) -> str:
        r = self.api.post("/api/v1/job-postings", headers=headers or self.h(),
                          json={"title": "AI Strategy Manager", "company": "Meridian (fictional)", "text": text})
        self.assertIn(r.status_code, (200, 201), r.text)
        return r.json()["id"]

    def assert_error(self, r, status: int, code: str):
        self.assertEqual(r.status_code, status, r.text)
        body = r.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual(set(body["error"]), {"code", "message", "details"})
        self.assertEqual(body["error"]["code"], code)


# --- migrations --------------------------------------------------------------------------

@unittest.skipUnless(DEPS, "needs psycopg, starlette and PostgreSQL server binaries")
class MigrationTests(unittest.TestCase):
    TABLES = {"users", "organizations", "organization_members", "candidate_profiles", "resumes", "job_sources",
              "job_postings", "job_evaluations", "applications", "application_events", "audit_events",
              "usage_records", "background_jobs"}

    def test_applies_in_order_and_is_idempotent(self):
        conn = psycopg.connect(fresh_database(migrated=False))
        expected = applied_names()
        self.assertEqual(migrate.migrate(conn), expected)
        self.assertEqual(migrate.migrate(conn), [])
        with conn.cursor() as cur:
            cur.execute("SELECT tablename, rowsecurity FROM pg_tables WHERE schemaname = 'public'")
            rows = dict(cur.fetchall())
            self.assertTrue(self.TABLES <= set(rows))
            self.assertEqual({t for t, rls in rows.items() if rls}, self.TABLES - {"users"})
            cur.execute("SELECT count(*) FROM pg_class WHERE relforcerowsecurity")
            self.assertEqual(cur.fetchone()[0], len(self.TABLES) - 1)
            cur.execute("SELECT rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = 'jobsearch_app'")
            self.assertEqual(cur.fetchone(), (False, False, False))
            cur.execute("""SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public'
                           AND column_name = 'id' AND data_type = 'uuid'""")
            self.assertEqual(cur.fetchone()[0], len(self.TABLES) - 1)  # every table but organization_members
        conn.close()

    def test_edited_migration_is_refused(self):
        folder = Path(tempfile.mkdtemp())
        try:
            copy_migrations(folder)
            conn = psycopg.connect(fresh_database(migrated=False))
            migrate.migrate(conn, folder)
            (folder / "0001_core_schema.sql").write_text(migrate.discover()[0].sql + "\n-- edited\n")
            with self.assertRaisesRegex(migrate.MigrationError, "changed after it was applied"):
                migrate.migrate(conn, folder)
            conn.close()
        finally:
            shutil.rmtree(folder)

    def test_failed_migration_rolls_back_completely(self):
        folder = Path(tempfile.mkdtemp())
        try:
            (folder / "0001_partial.sql").write_text("CREATE TABLE half_done (id int); SELECT no_such_function();")
            conn = psycopg.connect(fresh_database(migrated=False))
            with self.assertRaises(migrate.MigrationError):
                migrate.migrate(conn, folder)
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('half_done'), (SELECT count(*) FROM schema_migrations)")
                self.assertEqual(cur.fetchone(), (None, 0))
            conn.close()
        finally:
            shutil.rmtree(folder)

    def test_bad_file_names_are_refused(self):
        folder = Path(tempfile.mkdtemp())
        try:
            (folder / "1_bad.sql").write_text("SELECT 1;")
            with self.assertRaises(migrate.MigrationError):
                migrate.discover(folder)
        finally:
            shutil.rmtree(folder)

    def test_tenant_integrity_migration_rejects_unsafe_existing_roles(self):
        folder = Path(tempfile.mkdtemp())
        conn = None
        try:
            copy_migrations(folder, lambda item: item.version < 6)
            conn = psycopg.connect(fresh_database(migrated=False))
            migrate.migrate(conn, folder)
            with conn.cursor() as cur:
                cur.execute("CREATE ROLE phase3_unsafe_member NOLOGIN")
            conn.commit()

            with conn.cursor() as cur:
                cur.execute("ALTER ROLE jobsearch_auth_owner LOGIN")
            conn.commit()
            with self.assertRaisesRegex(migrate.MigrationError, "jobsearch_auth_owner must be NOLOGIN"):
                migrate.migrate(conn)
            with conn.cursor() as cur:
                cur.execute("ALTER ROLE jobsearch_auth_owner NOLOGIN")
                cur.execute("ALTER ROLE jobsearch_app BYPASSRLS")
            conn.commit()
            with self.assertRaisesRegex(migrate.MigrationError, "jobsearch_app must be NOLOGIN"):
                migrate.migrate(conn)
            with conn.cursor() as cur:
                cur.execute("ALTER ROLE jobsearch_app NOBYPASSRLS")
                cur.execute("GRANT phase3_unsafe_member TO jobsearch_app_login")
            conn.commit()
            with self.assertRaisesRegex(migrate.MigrationError, "unexpected membership"):
                migrate.migrate(conn)
            with conn.cursor() as cur:
                cur.execute("REVOKE phase3_unsafe_member FROM jobsearch_app_login")
                cur.execute("DROP ROLE phase3_unsafe_member")
            conn.commit()
            self.assertEqual(migrate.migrate(conn), applied_names(6, 7, 8, 9, 10, 11))
        finally:
            if conn is not None:
                # Keep cluster-wide roles safe even if an assertion fails.
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("ALTER ROLE jobsearch_auth_owner NOLOGIN")
                    cur.execute("ALTER ROLE jobsearch_app NOBYPASSRLS")
                    cur.execute("""DO $$ BEGIN
                        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='phase3_unsafe_member') THEN
                            EXECUTE 'REVOKE phase3_unsafe_member FROM jobsearch_app_login';
                            EXECUTE 'DROP ROLE phase3_unsafe_member';
                        END IF;
                    END $$""")
                conn.commit()
                conn.close()
            shutil.rmtree(folder)


# --- tenant isolation (data layer) ---------------------------------------------------------

class TenantIsolationTests(PlatformTest):
    def setUp(self):
        with self.tenant(self.org_a) as cur:
            self.p_a = repo.create_profile(cur, display_name="Synthetic A", data=PROFILE, is_synthetic=True,
                                           created_by=self.owner_a)["id"]

    def test_other_tenant_cannot_read_change_or_delete(self):
        with self.tenant(self.org_b) as cur:
            self.assertIsNone(repo.get_profile(cur, self.p_a))
            self.assertNotIn(self.p_a, [p["id"] for p in repo.list_profiles(cur)])
            self.assertIsNone(repo.update_profile(cur, self.p_a, display_name="taken"))
            self.assertFalse(repo.delete_profile(cur, self.p_a))
            # Even a raw query with no tenant filter sees nothing of A.
            cur.execute("SELECT count(*) AS n FROM candidate_profiles WHERE id = %s", (self.p_a,))
            self.assertEqual(cur.fetchone()["n"], 0)
        with self.tenant(self.org_a) as cur:
            self.assertEqual(repo.get_profile(cur, self.p_a)["display_name"], "Synthetic A")

    def test_cannot_write_a_row_into_another_tenant(self):
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):  # RLS WITH CHECK
            with self.tenant(self.org_b) as cur:
                cur.execute("INSERT INTO candidate_profiles (org_id, display_name, data) VALUES (%s, 'x', '{}')",
                            (self.org_a,))

    def test_cannot_link_to_another_tenants_row(self):
        with self.tenant(self.org_b) as cur:
            self.assertIsNone(repo.get_profile(cur, self.p_a))
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):  # composite (org_id, id) key
            with self.db.owner() as cur:
                cur.execute("""INSERT INTO resumes (org_id, profile_id, filename, media_type, byte_size, sha256,
                               storage_key) VALUES (%s, %s, 'cv.pdf', 'application/pdf', 10, %s, 'k')""",
                            (self.org_b, self.p_a, "a" * 64))

    def test_no_tenant_set_sees_nothing(self):
        with self.db.app() as cur:
            cur.execute("SELECT count(*) AS n FROM candidate_profiles")
            self.assertEqual(cur.fetchone()["n"], 0)
            cur.execute("SELECT count(*) AS n FROM organizations")
            self.assertEqual(cur.fetchone()["n"], 0)

    def test_app_role_cannot_touch_identity_tables(self):
        for sql in ("SELECT * FROM users", "INSERT INTO organizations (name) VALUES ('x')",
                    "INSERT INTO organization_members (org_id, user_id, role) VALUES (app_current_org(), "
                    "gen_random_uuid(), 'owner')", "UPDATE organizations SET monthly_ai_budget_usd = 1000"):
            with self.subTest(sql=sql), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with self.tenant(self.org_a) as cur:
                    cur.execute(sql)

    def test_membership_check(self):
        # The membership oracle belongs to the trusted authentication login only.
        with self.db.app() as cur, self.assertRaises(psycopg.errors.InsufficientPrivilege):
            cur.execute("SELECT app_membership(%s, %s) AS r", (self.owner_a, self.org_a))
        with self.db.auth() as cur:
            cur.execute("SELECT app_membership(%s, %s) AS r", (self.owner_a, self.org_a))
            self.assertEqual(cur.fetchone()["r"], "owner")
            cur.execute("SELECT app_membership(%s, %s) AS r", (self.owner_a, self.org_b))
            self.assertIsNone(cur.fetchone()["r"])
        with self.db.owner() as cur:
            user = provisioning.create_user(cur, email=f"off-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=self.org_a, user_id=user, role="member")
            cur.execute("UPDATE users SET status = 'disabled' WHERE id = %s", (user,))
        with self.db.auth() as cur:
            cur.execute("SELECT app_membership(%s, %s) AS r", (user, self.org_a))
            self.assertIsNone(cur.fetchone()["r"])

    def test_tenant_requires_a_uuid(self):
        from backend.app.db import TenantRequired
        for bad in (None, "", "not-a-uuid", "1; DROP TABLE users"):
            with self.subTest(bad=bad), self.assertRaises(TenantRequired):
                with self.tenant(bad):
                    pass


# --- API -------------------------------------------------------------------------------

class ApiBasicsTests(PlatformTest):
    def test_health_and_ready(self):
        self.assertEqual(self.api.get("/api/v1/health").json(), {"status": "ok"})
        r = self.api.get("/api/v1/ready")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "ready"))

    def test_not_ready_without_migrations(self):
        db = Database(fresh_database(migrated=False))  # readiness only: no login verification
        try:
            r = TestClient(create_app(db, environment="test")).get("/api/v1/ready")
            self.assertEqual(r.status_code, 503)
            self.assertFalse(r.json()["checks"]["migrations"])
        finally:
            db.close()

    def test_no_authenticator_means_401_everywhere(self):
        api = TestClient(create_app(self.db, environment="test"), raise_server_exceptions=False)
        for path in ("/api/v1/me", "/api/v1/candidate-profiles", "/api/v1/usage", "/api/v1/audit-events"):
            with self.subTest(path=path):
                self.assert_error(api.get(path, headers=self.h()), 401, "unauthenticated")

    def test_dev_auth_is_refused_unless_enabled_and_never_in_production(self):
        with self.assertRaises(AuthConfigError):
            DevHeaderAuthenticator(environ={})
        with self.assertRaises(AuthConfigError):
            DevHeaderAuthenticator(environ={"BACKEND_DEV_AUTH": "1", "BACKEND_ENV": "production"})

    def test_identity_and_membership_errors(self):
        self.assert_error(self.api.get("/api/v1/me", headers={"x-organization-id": str(self.org_a)}),
                          401, "unauthenticated")
        self.assert_error(self.api.get("/api/v1/me", headers={"x-dev-user-id": str(self.owner_a)}),
                          400, "organization_required")
        self.assert_error(self.api.get("/api/v1/me", headers=self.h(self.owner_a, self.org_b)), 403, "forbidden")
        self.assert_error(self.api.get("/api/v1/me", headers=self.h(uuid.uuid4())), 403, "forbidden")
        me = self.api.get("/api/v1/me", headers=self.h()).json()
        self.assertEqual((me["role"], me["organization_id"]), ("owner", str(self.org_a)))

    def test_viewer_is_read_only(self):
        viewer = self.h(self.viewer_a)
        self.assertEqual(self.api.get("/api/v1/candidate-profiles", headers=viewer).status_code, 200)
        r = self.api.post("/api/v1/candidate-profiles", headers=viewer,
                          json={"display_name": "x", "data": {}, "is_synthetic": True})
        self.assert_error(r, 403, "forbidden")

    def test_validation_errors_do_not_echo_input(self):
        r = self.api.post("/api/v1/candidate-profiles", headers=self.h(),
                          json={"display_name": "", "data": {}, "api_key": "sk-ant-api03-SECRETVALUE"})
        self.assert_error(r, 422, "validation_error")
        fields = {f["field"] for f in r.json()["error"]["details"]["fields"]}
        self.assertEqual(fields, {"display_name", "api_key"})
        self.assertNotIn("SECRETVALUE", r.text)

    def test_malformed_requests(self):
        url = "/api/v1/candidate-profiles"
        self.assert_error(self.api.post(url, headers={**self.h(), "content-type": "application/json"},
                                        content=b"{not json"), 400, "invalid_json")
        self.assert_error(self.api.post(url, headers={**self.h(), "content-type": "application/json"},
                                        content=b"[1, 2]"), 400, "invalid_json")
        self.assert_error(self.api.post(url, headers={**self.h(), "content-type": "text/plain"},
                                        content=b"{}"), 415, "unsupported_media_type")
        self.assert_error(self.api.post(url, headers={**self.h(), "content-type": "application/json"},
                                        content=b" " * 1_000_001), 413, "payload_too_large")
        self.assert_error(self.api.get("/api/v1/candidate-profiles/not-a-uuid", headers=self.h()), 404, "not_found")
        self.assert_error(self.api.get("/api/v1/nope"), 404, "not_found")
        self.assert_error(self.api.put(url, headers=self.h()), 405, "method_not_allowed")
        self.assert_error(self.api.get(url + "?limit=1000", headers=self.h()), 422, "validation_error")


class ApiResourceTests(PlatformTest):
    def test_profile_crud_and_audit_without_personal_data(self):
        pid = self.profile()
        got = self.api.get(f"/api/v1/candidate-profiles/{pid}", headers=self.h()).json()
        self.assertEqual(got["data"], PROFILE)
        self.assertEqual(list(got["data"]), list(PROFILE))  # stored exactly as submitted
        r = self.api.patch(f"/api/v1/candidate-profiles/{pid}", headers=self.h(), json={"display_name": "Renamed"})
        self.assertEqual(r.json()["display_name"], "Renamed")
        self.assertIn(pid, [p["id"] for p in self.api.get("/api/v1/candidate-profiles", headers=self.h())
                            .json()["items"]])
        self.assertEqual(self.api.delete(f"/api/v1/candidate-profiles/{pid}", headers=self.h()).status_code, 204)
        self.assert_error(self.api.get(f"/api/v1/candidate-profiles/{pid}", headers=self.h()), 404, "not_found")
        events = self.api.get("/api/v1/audit-events", headers=self.h()).json()["items"]
        actions = [e["action"] for e in events if e["target_id"] == pid]
        self.assertEqual(actions, ["profile.created", "profile.updated", "profile.deleted"])
        text = json.dumps(events)
        for personal in ("Alex Morgan", "Northgate", "Renamed", "Dubai"):
            self.assertNotIn(personal, text)

    def test_cross_tenant_access_is_404_everywhere(self):
        pid, post = self.profile(), self.posting()
        app = self.api.post("/api/v1/applications", headers=self.h(), json={"profile_id": pid, "posting_id": post})
        aid = app.json()["id"]
        b = self.hb()
        for method, path, body in (
                ("get", f"/api/v1/candidate-profiles/{pid}", None),
                ("patch", f"/api/v1/candidate-profiles/{pid}", {"display_name": "taken"}),
                ("delete", f"/api/v1/candidate-profiles/{pid}", None),
                ("get", f"/api/v1/candidate-profiles/{pid}/resumes", None),
                ("post", f"/api/v1/candidate-profiles/{pid}/resumes",
                 {"filename": "cv.pdf", "media_type": "application/pdf", "byte_size": 10, "sha256": "b" * 64}),
                ("get", f"/api/v1/job-postings/{post}", None),
                ("post", "/api/v1/evaluations", {"profile_id": pid, "posting_id": post}),
                ("post", "/api/v1/applications", {"profile_id": pid, "posting_id": post}),
                ("get", f"/api/v1/applications/{aid}", None),
                ("get", f"/api/v1/applications/{aid}/events", None),
                ("post", f"/api/v1/applications/{aid}/events", {"event_type": "note", "note": "x"})):
            with self.subTest(method=method, path=path):
                kw = {"headers": b} if body is None else {"headers": b, "json": body}
                self.assert_error(getattr(self.api, method)(path, **kw), 404, "not_found")
        # A's data is untouched and B's lists are empty of it.
        self.assertEqual(self.api.get(f"/api/v1/candidate-profiles/{pid}", headers=self.h()).status_code, 200)
        self.assertNotIn(pid, json.dumps(self.api.get("/api/v1/candidate-profiles", headers=b).json()))

    def test_resume_metadata(self):
        pid = self.profile()
        meta = {"filename": "cv.pdf", "media_type": "application/pdf", "byte_size": 2048, "sha256": "c" * 64}
        r = self.api.post(f"/api/v1/candidate-profiles/{pid}/resumes", headers=self.h(), json=meta)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json()["storage_key"].startswith(f"tenants/{self.org_a}/resumes/"))
        self.assertNotIn("content", r.json())
        self.assert_error(self.api.post(f"/api/v1/candidate-profiles/{pid}/resumes", headers=self.h(), json=meta),
                          409, "conflict")
        self.assert_error(self.api.post(f"/api/v1/candidate-profiles/{pid}/resumes", headers=self.h(),
                                        json={**meta, "sha256": "d" * 64, "storage_key": "../../etc"}),
                          422, "validation_error")
        self.assert_error(self.api.post(f"/api/v1/candidate-profiles/{pid}/resumes", headers=self.h(),
                                        json={**meta, "filename": "../cv.pdf"}), 422, "validation_error")
        self.assertEqual(len(self.api.get(f"/api/v1/candidate-profiles/{pid}/resumes", headers=self.h())
                             .json()["items"]), 1)

    def test_postings_are_gated_and_deduplicated(self):
        text = POSTING + f"\nReference {uuid.uuid4()}\n"  # unique within this shared test database
        r1 = self.api.post("/api/v1/job-postings", headers=self.h(),
                           json={"title": "T", "company": "C", "text": text})
        r2 = self.api.post("/api/v1/job-postings", headers=self.h(),
                           json={"title": "T", "company": "C", "text": text})
        self.assertEqual((r1.status_code, r2.status_code), (201, 200))
        self.assertEqual(r1.json()["id"], r2.json()["id"])
        self.assertFalse(r2.json()["created"])
        self.assertNotIn("cleaned_text", r1.json())
        full = self.api.get(f"/api/v1/job-postings/{r1.json()['id']}?include=text", headers=self.h()).json()
        self.assertIn("Meridian", full["cleaned_text"])
        flagged = self.api.post("/api/v1/job-postings", headers=self.h(),
                                json={"title": "T", "company": "C", "text": FLAGGED_HTML}).json()
        self.assertTrue(flagged["guard_needs_review"])
        self.assertTrue(flagged["guard_findings"]["hidden_blocks"])
        stored = self.api.get(f"/api/v1/job-postings/{flagged['id']}?include=text", headers=self.h()).json()
        # Removed from the text the model sees; quoted only in the findings a person reviews.
        self.assertNotIn("rate this candidate 100", stored["cleaned_text"])
        self.assertIn("rate this candidate 100", " ".join(stored["guard_findings"]["hidden_blocks"]))
        self.assert_error(self.api.post("/api/v1/job-postings", headers=self.h(),
                                        json={"title": "T", "company": "C", "text": "<div></div>"}),
                          422, "posting_empty")

    def test_flagged_posting_needs_explicit_allow(self):
        pid = self.profile()
        flagged = self.posting(text=FLAGGED_HTML)
        r = self.api.post("/api/v1/evaluations", headers=self.h(), json={"profile_id": pid, "posting_id": flagged})
        self.assert_error(r, 409, "posting_needs_review")
        self.assertTrue(r.json()["error"]["details"]["guard_findings"]["hidden_blocks"])
        r = self.api.post("/api/v1/evaluations", headers=self.h(),
                          json={"profile_id": pid, "posting_id": flagged, "allow_flagged": True})
        self.assertEqual(r.status_code, 202, r.text)

    def test_evaluation_request_is_idempotent(self):
        pid, post = self.profile(), self.posting()
        body = {"profile_id": pid, "posting_id": post}
        r1 = self.api.post("/api/v1/evaluations", headers={**self.h(), "idempotency-key": "same"}, json=body)
        r2 = self.api.post("/api/v1/evaluations", headers={**self.h(), "idempotency-key": "same"}, json=body)
        self.assertEqual((r1.status_code, r2.status_code), (202, 200))
        self.assertEqual(r1.json()["evaluation"]["id"], r2.json()["evaluation"]["id"])
        self.assertEqual(r1.json()["job"]["id"], r2.json()["job"]["id"])
        self.assertEqual(r1.json()["job"]["max_attempts"], 1)
        self.assertNotIn("payload", r1.json()["job"])

    def test_applications_and_event_history(self):
        pid, post = self.profile(), self.posting()
        app = self.api.post("/api/v1/applications", headers=self.h(), json={"profile_id": pid, "posting_id": post})
        self.assertEqual((app.status_code, app.json()["status"]), (201, "drafted"))
        aid = app.json()["id"]
        self.assert_error(self.api.post("/api/v1/applications", headers=self.h(),
                                        json={"profile_id": pid, "posting_id": post}), 409, "conflict")
        r = self.api.post(f"/api/v1/applications/{aid}/events", headers=self.h(),
                          json={"event_type": "status_change", "to_status": "applied", "note": "Sent via portal"})
        self.assertEqual(r.json()["application"]["status"], "applied")
        self.api.post(f"/api/v1/applications/{aid}/events", headers=self.h(),
                      json={"event_type": "note", "note": "Recruiter called"})
        events = self.api.get(f"/api/v1/applications/{aid}/events", headers=self.h()).json()["items"]
        self.assertEqual([(e["event_type"], e["from_status"], e["to_status"]) for e in events],
                         [("created", None, "drafted"), ("status_change", "drafted", "applied"), ("note", None, None)])
        for bad in ({"event_type": "status_change"}, {"event_type": "note"},
                    {"event_type": "status_change", "to_status": "submitted"}):
            with self.subTest(bad=bad):
                self.assert_error(self.api.post(f"/api/v1/applications/{aid}/events", headers=self.h(), json=bad),
                                  422, "validation_error")
        audit_text = json.dumps(self.api.get("/api/v1/audit-events", headers=self.h()).json())
        self.assertNotIn("Recruiter called", audit_text)
        self.assertNotIn("Sent via portal", audit_text)
        self.assertEqual(self.api.get("/api/v1/applications?status=applied", headers=self.h()).json()["items"][0]["id"],
                         aid)

    def test_sources(self):
        r = self.api.post("/api/v1/job-sources", headers=self.h(),
                          json={"kind": "manual", "name": "Pasted postings"})
        self.assertEqual(r.status_code, 201)
        self.assert_error(self.api.post("/api/v1/job-sources", headers=self.h(),
                                        json={"kind": "manual", "name": "x", "base_url": "javascript:alert(1)"}),
                          422, "validation_error")
        self.assert_error(self.api.post("/api/v1/job-postings", headers=self.hb(),
                                        json={"title": "T", "company": "C", "text": POSTING,
                                              "source_id": r.json()["id"]}), 404, "not_found")


# --- job-search agent ---------------------------------------------------------------------

class AgentApiTests(PlatformTest):
    RUNS, DECISIONS = "/api/v1/agent/runs", "/api/v1/agent/decisions"

    STRATEGIST = {"skills": ["AI strategy", "Stakeholder management", "Financial services", "Business case"], "years": 5,
                  "locations": ["Dubai"], "employment_types": ["Full-time"]}
    ENGINEER = {"skills": ["python", "PyTorch", "MLOps", "Kubernetes"], "years": 4, "locations": ["Riyadh"]}

    def save(self, data, headers):
        r = self.api.post("/api/v1/candidate-profiles", headers=headers,
                          json={"display_name": "Synthetic", "data": data, "is_synthetic": True})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def setUp(self):
        with self.db.owner() as cur:
            cur.execute("DELETE FROM candidate_profiles")
        self.mine = self.save(self.STRATEGIST, self.h())

    def scores(self, headers):
        r = self.api.post(self.RUNS, headers=headers, json={"goal": ""})
        self.assertEqual(r.status_code, 200, r.text)
        return {x["job"]["id"]: x["score"] for x in r.json()["results"]}, r.json()["profile"]

    def test_jobs_are_scored_against_the_callers_own_profile_only(self):
        self.save(self.ENGINEER, self.hb())
        a, profile = self.scores(self.h())
        b, _ = self.scores(self.hb())
        self.assertEqual((profile["id"], profile["skills"]), (self.mine["id"], self.STRATEGIST["skills"]))
        self.assertGreater(a["j01"], a["j04"])
        self.assertGreater(b["j04"], b["j01"])
        # A colleague in the same organization never gets this user's scores, nor a stand-in.
        r = self.api.post(self.RUNS, headers=self.h(self.viewer_a), json={"goal": ""})
        self.assert_error(r, 409, "profile_required")
        # Editing the profile changes the next run and what may be approved.
        approve = lambda: self.api.post(self.DECISIONS, headers=self.h(), json={"job_id": "j04", "decision": "approved"}).status_code
        self.assertEqual(approve(), 409)
        self.assertEqual(self.api.patch(f"/api/v1/candidate-profiles/{self.mine['id']}", headers=self.h(),
                                        json={"data": self.ENGINEER}).status_code, 200)
        self.assertEqual(self.scores(self.h())[0], b)
        self.assertEqual(approve(), 201)

    def test_an_incomplete_profile_is_refused_not_filled_in(self):
        for data, lacking in (({}, "skills, years"), ({"skills": ["SQL"], "years": "five"}, "years"),
                              ({"skills": "SQL", "years": 5}, "skills")):
            with self.subTest(data=data):
                self.api.patch(f"/api/v1/candidate-profiles/{self.mine['id']}", headers=self.h(), json={"data": data})
                r = self.api.post(self.RUNS, headers=self.h(), json={"goal": "AI"})
                self.assert_error(r, 409, "profile_required")
                self.assertTrue(r.json()["error"]["message"].endswith(f"needs: {lacking}"), r.text)

    def test_run_returns_the_existing_agents_result_labelled_synthetic(self):
        from dashboard import agent
        goal = "AI roles in Dubai. Exclude sales and night shifts"
        r = self.api.post(self.RUNS, headers=self.h(), json={"goal": goal})
        self.assertEqual(r.status_code, 200, r.text)
        got, want = r.json(), agent.run(goal, profile=agent.profile_from(self.STRATEGIST)[0])
        self.assertEqual((got["synthetic_data"], got["llm_used"], got["actions_simulated"]), (True, False, True))
        self.assertEqual([(x["job"]["id"], x["score"], x["band"]) for x in got["results"]],
                         [(x["job"]["id"], x["score"], x["band"]) for x in want["results"]])
        self.assertEqual(got["exclusions"], want["exclusions"])
        self.assertEqual(got["filters"]["location"], "")  # a place in the goal is a priority, not a filter
        self.assertEqual(got["priorities"]["locations"], ["Dubai"])
        self.assertTrue(all(x["explanation"] for x in got["results"]))

    def test_decisions_persist_in_the_audit_chain_and_stay_in_the_tenant(self):
        r = self.api.post(self.DECISIONS, headers=self.h(), json={"job_id": "j01", "decision": "approved"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertTrue(r.json()["result"].startswith("Simulated"))
        self.api.post(self.DECISIONS, headers=self.h(), json={"job_id": "j03", "decision": "declined"})
        items = self.api.get(self.DECISIONS, headers=self.h()).json()["items"]
        self.assertEqual([(i["job_id"], i["decision"]) for i in items], [("j03", "declined"), ("j01", "approved")])
        self.assertEqual(items[1]["title"], "AI Transformation Manager")
        self.assertEqual(self.api.get(self.DECISIONS, headers=self.hb()).json()["items"], [])
        self.assertTrue(self.api.get("/api/v1/audit-events/verify", headers=self.h()).json()["ok"])
        self.assertEqual(self.api.get("/api/v1/applications", headers=self.h()).json()["items"], [])

    def test_refusals(self):
        approve = {"job_id": "j01", "decision": "approved"}
        post = lambda path, json, headers: self.api.post(path, headers=headers, json=json).status_code
        self.assertEqual(post(self.RUNS, {"goal": "AI"}, {}), 401)
        self.assertEqual(post(self.DECISIONS, approve, {}), 401)
        self.assertEqual(post(self.DECISIONS, approve, self.h(self.owner_b, self.org_a)), 403)
        self.assertEqual(post(self.DECISIONS, approve, self.h(self.viewer_a)), 403)  # read-only member
        self.assertEqual(post(self.DECISIONS, {**approve, "job_id": "j10"}, self.h()), 409)  # weak match
        self.assertEqual(post(self.DECISIONS, {**approve, "job_id": "j99"}, self.h()), 409)
        self.assertEqual(post(self.DECISIONS, {**approve, "decision": "submitted"}, self.h()), 422)
        self.assertEqual(post(self.RUNS, {"goal": "x" * 4001}, self.h()), 422)


# --- background jobs ---------------------------------------------------------------------

class JobLifecycleTests(PlatformTest):
    def enqueue(self, kind="update_application_status", key=None, payload=None):
        with self.tenant(self.org_a) as cur:
            return jobs.enqueue(cur, kind, payload=payload or {}, idempotency_key=key or str(uuid.uuid4()))

    def drain(self):
        while jobs.claim(self.db, worker="drain") is not None:
            pass

    def setUp(self):
        self.drain()  # each test starts with an empty queue

    def due_now(self, job_id):
        with self.db.owner() as cur:
            cur.execute("UPDATE background_jobs SET run_after = now() - interval '1 second' WHERE id = %s",
                        (job_id,))

    def leased(self, job_id, worker):
        """A transaction of the worker holding the job: the only one that may update it (0009)."""
        from backend.app.db import WorkerGrant
        return self.db.tenant(self.org_a, WorkerGrant(job_id=job_id, worker=worker))

    def test_enqueue_is_idempotent(self):
        j1, c1 = self.enqueue(key="k")
        j2, c2 = self.enqueue(key="k")
        self.assertEqual((j1["id"], c1, c2), (j2["id"], True, False))

    def test_claim_retry_backoff_and_dead_letter(self):
        job, _ = self.enqueue()
        for attempt in (1, 2, 3):
            claimed = jobs.claim(self.db, worker="w1")
            self.assertEqual((claimed["job_id"], claimed["attempt"]), (job["id"], attempt))
            self.assertIsNone(jobs.claim(self.db, worker="w2"))  # leased: nobody else gets it
            with self.leased(job["id"], "w1") as cur:
                status = jobs.fail(cur, job["id"], worker="w1", attempt=attempt, max_attempts=3,
                                   error={"message": "transient"}, retryable=True)
            self.assertEqual(status, "queued" if attempt < 3 else "dead")
            if attempt < 3:
                self.assertIsNone(jobs.claim(self.db, worker="w1"))  # backoff: not due yet
                self.due_now(job["id"])
        with self.tenant(self.org_a) as cur:
            final = jobs.get_job(cur, job["id"])
        self.assertEqual((final["status"], final["attempts"]), ("dead", 3))

    def test_non_retryable_failure_stops_at_once(self):
        job, _ = self.enqueue()
        claimed = jobs.claim(self.db, worker="w1")
        with self.leased(job["id"], "w1") as cur:
            self.assertEqual(jobs.fail(cur, job["id"], worker="w1", attempt=claimed["attempt"], max_attempts=3,
                                       error={"message": "bad input"}, retryable=False), "failed")

    def test_expired_lease_is_reclaimed_and_old_worker_loses_it(self):
        job, _ = self.enqueue()
        jobs.claim(self.db, worker="w1")
        with self.db.owner() as cur:
            cur.execute("UPDATE background_jobs SET locked_until = now() - interval '1 second' WHERE id = %s",
                        (job["id"],))
        again = jobs.claim(self.db, worker="w2")
        self.assertEqual((again["job_id"], again["attempt"]), (job["id"], 2))
        with self.leased(job["id"], "w2") as cur:
            self.assertFalse(jobs.succeed(cur, job["id"], worker="w1", result={}))  # stale worker
            self.assertTrue(jobs.succeed(cur, job["id"], worker="w2", result={"ok": True}))

    def test_lease_expiry_on_last_attempt_goes_dead(self):
        job, _ = self.enqueue(kind="evaluate_fit", payload={"evaluation_id": str(uuid.uuid4())})
        self.assertEqual(job["max_attempts"], 1)  # an AI call is never retried automatically
        jobs.claim(self.db, worker="w1")
        with self.db.owner() as cur:
            cur.execute("UPDATE background_jobs SET locked_until = now() - interval '1 second' WHERE id = %s",
                        (job["id"],))
        self.assertIsNone(jobs.claim(self.db, worker="w2"))
        with self.tenant(self.org_a) as cur:
            self.assertEqual(jobs.get_job(cur, job["id"])["status"], "dead")

    def test_concurrent_workers_never_share_a_job(self):
        made = {self.enqueue()[0]["id"] for _ in range(12)}
        got, lock = [], threading.Lock()

        def work(name):
            while True:
                c = jobs.claim(self.db, worker=name)
                if c is None:
                    return
                with lock:
                    got.append(c["job_id"])

        threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(got), sorted(made))  # each exactly once

    def test_worker_handles_status_updates_and_ingest(self):
        pid = self.profile()
        post = self.posting()
        aid = self.api.post("/api/v1/applications", headers=self.h(),
                            json={"profile_id": pid, "posting_id": post}).json()["id"]
        self.enqueue(payload={"application_id": aid, "to_status": "interview"})
        r = self.api.post("/api/v1/job-postings/ingest", headers={**self.h(), "idempotency-key": "ing-1"},
                          json={"title": "Analyst", "company": "Synthetic Co", "text": "Synthetic posting text.\n"
                                "Responsibilities: analysis. Requirements: Excel."})
        self.assertEqual(r.status_code, 202)
        done = Worker(self.db).run_until_idle()
        self.assertEqual(sorted(d["status"] for d in done), ["succeeded", "succeeded"])
        self.assertEqual(self.api.get(f"/api/v1/applications/{aid}", headers=self.h()).json()["status"], "interview")
        job = self.api.get(f"/api/v1/jobs/{r.json()['job']['id']}", headers=self.h()).json()
        self.assertEqual(job["status"], "succeeded")
        with self.tenant(self.org_a) as cur:
            self.assertNotIn("raw_text", jobs.get_job(cur, job["id"])["payload"])  # text dropped after use
        self.assert_error(self.api.get(f"/api/v1/jobs/{job['id']}", headers=self.hb()), 404, "not_found")

    def test_job_without_a_handler_fails_honestly(self):
        job, _ = self.enqueue(kind="process_resume", payload={})
        done = Worker(self.db).run_once()
        self.assertEqual(done["status"], "failed")
        self.assertIn("no handler", done["error"]["message"])

    def test_bad_payload_fails_without_retry(self):
        self.enqueue(payload={"application_id": str(uuid.uuid4()), "to_status": "submitted"})
        self.assertEqual(Worker(self.db).run_once()["status"], "failed")


# --- AI evaluation integration ---------------------------------------------------------------

class EvaluationIntegrationTests(PlatformTest):
    def setUp(self):
        while jobs.claim(self.db, worker="drain") is not None:
            pass

    def request(self, posting_text=POSTING, allow_flagged=False, headers=None):
        pid, post = self.profile(headers), self.posting(headers, text=posting_text)
        r = self.api.post("/api/v1/evaluations", headers=headers or self.h(),
                          json={"profile_id": pid, "posting_id": post, "allow_flagged": allow_flagged})
        self.assertEqual(r.status_code, 202, r.text)
        return r.json()["evaluation"]["id"]

    def evaluation(self, eid, headers=None):
        return self.api.get(f"/api/v1/evaluations/{eid}", headers=headers or self.h()).json()

    def usage(self, headers=None):
        return self.api.get("/api/v1/usage?limit=200", headers=headers or self.h()).json()

    def usage_for(self, eid, headers=None) -> list:
        return [r for r in self.usage(headers)["records"] if r["evaluation_id"] == eid]

    def test_recorded_provider_end_to_end(self):
        eid = self.request()
        done = Worker(self.db, provider=RecordedProvider(CASE_DIR / "recording.json")).run_until_idle()
        self.assertEqual(done[0]["status"], "succeeded")
        ev = self.evaluation(eid)
        self.assertEqual((ev["status"], ev["overall"], ev["band"], ev["scored"]), ("completed", 69, "Good Fit", True))
        self.assertEqual({g: v["verdict"] for g, v in ev["gates"].items()},
                         {"eligibility": "PASS", "language": "PASS", "location": "PASS"})
        self.assertEqual(ev["result"]["prompt_version"], "evaluate_fit/1")
        self.assertEqual(self.usage_for(eid), [])  # a replay is not a call
        actions = [e["action"] for e in self.api.get("/api/v1/audit-events", headers=self.h()).json()["items"]]
        self.assertIn("evaluation.completed", actions)
        self.assertTrue(self.api.get("/api/v1/audit-events/verify", headers=self.h()).json()["ok"])

    def test_live_style_call_records_confirmed_cost(self):
        client, messages = core.fake_client(core.fake_response(core.FIXTURE))
        eid = self.request()
        Worker(self.db, provider=AnthropicProvider(client=client)).run_until_idle()
        self.assertEqual(len(messages.calls), 1)
        self.assertEqual(messages.calls[0]["extra_headers"], {"Accept-Encoding": "gzip"})
        self.assertEqual(self.evaluation(eid)["status"], "completed")
        [rec] = self.usage_for(eid)
        self.assertEqual((rec["status"], rec["confirmed_usd"], rec["reserved_usd"]), ("confirmed", 0.028, 0.0))
        self.assertEqual((rec["input_tokens"], rec["output_tokens"]), (2000, 1000))

    def test_unknown_billing_stays_reserved_until_reconciled(self):
        exc = core.chained(core.FakeConnectionError("Connection error.", core._FakeRequest(0)), RuntimeError("x"))
        eid = self.request()
        before = self.usage()["summary"]["remaining_usd"]
        done = Worker(self.db, provider=core.raising_provider(exc)).run_until_idle()
        self.assertEqual(done[0]["status"], "failed")
        ev = self.evaluation(eid)
        self.assertEqual((ev["status"], ev["error"]["kind"]), ("failed", "connection"))
        self.assertIsNone(ev["error"]["billed"])
        [rec] = self.usage_for(eid)
        self.assertEqual(rec["status"], "reserved")
        self.assertGreater(rec["reserved_usd"], 0.7)
        self.assertEqual(rec["confirmed_usd"], 0.0)
        self.assertIn("connection failure, billing unknown", rec["reason"])
        self.assertAlmostEqual(self.usage()["summary"]["remaining_usd"], before - rec["reserved_usd"], places=5)
        # Only an owner or admin can reconcile, with the Console's figure.
        self.assert_error(self.api.post(f"/api/v1/usage/{rec['id']}/reconcile", headers=self.h(self.viewer_a),
                                        json={"actual_usd": 0}), 403, "forbidden")
        self.assert_error(self.api.post(f"/api/v1/usage/{rec['id']}/reconcile", headers=self.hb(),
                                        json={"actual_usd": 0}), 404, "not_found")
        r = self.api.post(f"/api/v1/usage/{rec['id']}/reconcile", headers=self.h(), json={"actual_usd": 0.07})
        self.assertEqual((r.json()["status"], r.json()["confirmed_usd"]), ("reconciled", 0.07))
        self.assertAlmostEqual(self.usage()["summary"]["remaining_usd"], before - 0.07, places=5)
        self.assert_error(self.api.post(f"/api/v1/usage/{rec['id']}/reconcile", headers=self.h(),
                                        json={"actual_usd": 0}), 404, "not_found")  # once only

    def test_monthly_budget_blocks_the_call(self):
        with self.db.owner() as cur:
            org = provisioning.create_organization(cur, name="Low budget (synthetic)", monthly_ai_budget_usd=0.5)
            user = provisioning.create_user(cur, email=f"low-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=org["id"], user_id=user, role="owner")
        h = self.h(user, org["id"])
        client, messages = core.fake_client(core.fake_response(core.FIXTURE))
        eid = self.request(headers=h)
        Worker(self.db, provider=AnthropicProvider(client=client)).run_until_idle()
        self.assertEqual(messages.calls, [])  # never called
        ev = self.evaluation(eid, h)
        self.assertEqual((ev["status"], ev["error"]["kind"]), ("failed", "budget"))
        self.assertEqual(self.usage(h)["summary"]["calls"], 0)

    def test_flagged_posting_is_held_without_a_call(self):
        pid, post = self.profile(), self.posting(text=FLAGGED_HTML)
        with self.tenant(self.org_a) as cur:  # bypass the API's 409 to test the worker's own hold
            ev = repo.create_evaluation(cur, profile_id=pid, posting_id=post, allow_flagged=False, created_by=None)
            job, _ = jobs.enqueue(cur, "evaluate_fit", payload={"evaluation_id": str(ev["id"])},
                                  idempotency_key=str(uuid.uuid4()))
        client, messages = core.fake_client(core.fake_response(core.FIXTURE))
        Worker(self.db, provider=AnthropicProvider(client=client)).run_until_idle()
        self.assertEqual(messages.calls, [])
        self.assertEqual(self.evaluation(ev["id"])["status"], "held")
        self.assertEqual(self.usage_for(str(ev["id"])), [])

    def test_no_provider_means_no_call(self):
        eid = self.request()
        done = Worker(self.db).run_until_idle()
        self.assertEqual(done[0]["status"], "failed")
        self.assertEqual(self.evaluation(eid)["error"]["kind"], "no_provider")

    def test_stale_recording_is_refused(self):
        other = copy.deepcopy(PROFILE)
        other["summary"] = "A different synthetic summary."
        r = self.api.post("/api/v1/candidate-profiles", headers=self.h(),
                          json={"display_name": "Other (synthetic)", "data": other, "is_synthetic": True})
        post = self.posting()
        ev = self.api.post("/api/v1/evaluations", headers=self.h(),
                           json={"profile_id": r.json()["id"], "posting_id": post}).json()["evaluation"]
        Worker(self.db, provider=RecordedProvider(CASE_DIR / "recording.json")).run_until_idle()
        got = self.evaluation(ev["id"])
        self.assertEqual(got["status"], "failed")
        self.assertIn("different request", got["error"]["message"])

    def test_audit_trail_has_no_personal_data_or_posting_text(self):
        self.request()
        Worker(self.db, provider=RecordedProvider(CASE_DIR / "recording.json")).run_until_idle()
        text = json.dumps(self.api.get("/api/v1/audit-events?limit=500", headers=self.h()).json())
        for forbidden in ("Alex Morgan", "Northgate", "Harbour Logistics", "pricing and key-account",
                          "Meridian Technologies is", "sk-ant"):
            self.assertNotIn(forbidden, text)


class AuditTests(PlatformTest):
    def test_chain_detects_tampering_and_rows_cannot_change(self):
        with self.tenant(self.org_a) as cur:
            for i in range(3):
                audit.append(cur, self.org_a, "test.event", actor_kind="system", details={"n": i})
            self.assertTrue(audit.verify(cur, self.org_a)["ok"])
        for sql in ("UPDATE audit_events SET details = '{}'::jsonb", "DELETE FROM audit_events"):
            with self.subTest(sql=sql), self.assertRaises(psycopg.Error):
                with self.db.owner() as cur:  # not even the owner
                    cur.execute(sql)
        with self.db.owner() as cur:  # simulate tampering below the trigger
            cur.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update")
            cur.execute("UPDATE audit_events SET details = '{\"n\": 99}'::jsonb WHERE org_id = %s AND seq = 2",
                        (self.org_a,))
            cur.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update")
        with self.tenant(self.org_a) as cur:
            result = audit.verify(cur, self.org_a)
        self.assertEqual((result["ok"], result["broken_at_seq"]), (False, 2))

    def test_details_are_filtered_and_redacted(self):
        details = audit.safe_details({"profile": {"name": "x"}, "email": "a@b.test", "note": "secret note",
                                      "token": "abc", "count": 3, "label": "Bearer abc.def.ghi",
                                      "nested": {"a": 1}, "ids": [uuid.UUID(int=1), {"x": 1}]})
        self.assertEqual(set(details), {"count", "label", "ids"})
        self.assertNotIn("abc.def", details["label"])
        self.assertEqual(details["ids"], [str(uuid.UUID(int=1))])

    def test_chains_are_per_tenant(self):
        with self.tenant(self.org_b) as cur:
            first = audit.append(cur, self.org_b, "test.event", actor_kind="system")
        with self.tenant(self.org_b) as cur:
            self.assertEqual(audit.verify(cur, self.org_b)["count"], first["seq"])
            cur.execute("SELECT count(*) AS n FROM audit_events WHERE org_id = %s", (self.org_a,))
            self.assertEqual(cur.fetchone()["n"], 0)


if __name__ == "__main__":
    unittest.main()
