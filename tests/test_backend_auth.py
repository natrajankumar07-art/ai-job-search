"""Phase 3 authentication tests using synthetic accounts and a local PostgreSQL cluster."""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import httpx
    import psycopg
    import psycopg.errors
    from cryptography.hazmat.primitives.asymmetric import rsa
    from starlette.testclient import TestClient
    from joserfc import jwk, jwt
    from backend.db import ephemeral, migrate
    from backend.api.app import create_app
    from backend.api import app as api_module
    from backend.api.auth import (AuthConfigError, DevHeaderAuthenticator, OIDCAuthenticator, PostgresLoginLimiter,
                                  SessionAuthenticator, hash_password, new_session_token, session_digest, verify_password)
    from backend.app.db import Database
    from backend.app import mailer as mail
    from backend.app import provisioning
    DEPS = ephemeral.available()
except ImportError:
    DEPS = False

if not DEPS and os.environ.get("BACKEND_AUTH_TESTS_REQUIRED") == "1":
    raise RuntimeError("Auth tests require Authlib, argon2-cffi, Starlette, psycopg and PostgreSQL binaries")


@unittest.skipUnless(DEPS, "requires authentication dependencies and PostgreSQL binaries")
class AuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pg = ephemeral.EphemeralPostgres().start()
        cls.addClassCleanup(cls.pg.stop)  # also when the rest of the setup fails
        cls.dsn = cls.pg.create_database("auth_test")
        conn = psycopg.connect(cls.dsn)
        migrate.migrate(conn)
        conn.close()
        cls.db = Database(cls.dsn.replace("user=postgres", "user=jobsearch_app_login"),
                          auth_dsn=cls.dsn.replace("user=postgres", "user=jobsearch_auth_login"),
                          worker_dsn=cls.dsn.replace("user=postgres", "user=jobsearch_worker_login"),
                          owner_dsn=cls.dsn, maxconn=12, verify_logins=True)
        cls.api = TestClient(create_app(cls.db, authenticator=SessionAuthenticator(), environment="test",
                                        password_registration=True), raise_server_exceptions=False)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.pg.stop()

    def setUp(self):
        self.api.cookies.clear()
        with self.db.owner() as cur:
            cur.execute("DELETE FROM auth_login_attempts")

    def register(self, email=None):
        email = email or f"{uuid.uuid4()}@example.test"
        self.activation_token = new_session_token()
        with patch("backend.api.app.new_session_token", return_value=self.activation_token):
            response = self.api.post("/api/v1/auth/register", json={
                "email": email, "display_name": "Synthetic Test", "password": "synthetic-password-123",
            })
        return email, response

    def activate(self, token):
        return self.api.post("/api/v1/auth/activate", json={"token": token})

    def user_org(self, email):
        with self.db.owner() as cur:
            cur.execute("SELECT u.id,m.org_id FROM users u JOIN organization_members m ON m.user_id=u.id WHERE u.email=%s", (email,))
            return cur.fetchone()

    def user_id(self, email):
        with self.db.owner() as cur:
            cur.execute("SELECT id FROM users WHERE email=%s", (email,))
            return cur.fetchone()["id"]

    def test_untrusted_application_role_cannot_cross_auth_boundary(self):
        email, response = self.register()
        self.assertEqual((response.status_code, response.json()), (202, {"status": "accepted"}))
        self.assertEqual(self.activate(self.activation_token).status_code, 200)
        user_id = self.user_id(email)
        with self.db.app() as cur:
            cur.execute("SELECT session_user AS login, current_user AS effective")
            roles = cur.fetchone()
            self.assertEqual(roles["login"], "jobsearch_app_login")
            self.assertEqual(roles["effective"], "jobsearch_app")
            for sql, args in (
                ("SELECT auth_create_session(%s,%s,%s,now()+interval '12 hours')", (
                    user_id, session_digest("attacker-known-session"), session_digest("attacker-known-csrf"))),
                ("SELECT * FROM auth_oidc_identity(%s,%s,%s,%s)", (
                    "https://forged.example.test", "forged-subject", "forged@example.test", "Forged")),
                ("SELECT auth_register_pending(%s,%s,%s,%s)", (
                    f"forged-{uuid.uuid4()}@example.test", "Forged", "not-a-real-hash", session_digest("forged-activation"))),
                ("SELECT auth_activate(%s)", (session_digest("forged-activation"),)),
                ("SELECT auth_set_org_role(%s,%s,%s,%s)", (
                    user_id, uuid.uuid4(), user_id, "organization_admin")),
                ("SELECT auth_issue_tenant_context(%s,%s,1,'1'::xid8)", (
                    session_digest("not-a-live-session"), uuid.uuid4())),
                ("SELECT worker_issue_tenant_context(%s,1,'1'::xid8)", (uuid.uuid4(),)),
                ("SELECT * FROM worker_claim_job('forged',60,ARRAY['ingest_posting'])", ()),
            ):
                cur.execute("SAVEPOINT denied_auth_operation")
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(sql, args)
                    cur.fetchall()
                cur.execute("ROLLBACK TO SAVEPOINT denied_auth_operation")
                cur.execute("RELEASE SAVEPOINT denied_auth_operation")
            cur.execute("SAVEPOINT denied_auth_operation")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("INSERT INTO organization_members(org_id,user_id,role,app_role) VALUES(%s,%s,'owner','candidate')",
                            (uuid.uuid4(), user_id))
            cur.execute("ROLLBACK TO SAVEPOINT denied_auth_operation")
            cur.execute("RELEASE SAVEPOINT denied_auth_operation")
            cur.execute("SAVEPOINT denied_auth_operation")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SET ROLE jobsearch_auth_login")
            cur.execute("ROLLBACK TO SAVEPOINT denied_auth_operation")
        with self.db.owner() as cur:
            cur.execute("SELECT count(*) AS n FROM oidc_identities WHERE subject='forged-subject'")
            self.assertEqual(cur.fetchone()["n"], 0)
            cur.execute("SELECT count(*) AS n FROM auth_sessions WHERE user_id=%s", (user_id,))
            self.assertEqual(cur.fetchone()["n"], 0)

    def test_database_tenant_context_cannot_be_forged_or_reused_across_tenants(self):
        email, response = self.register()
        self.assertEqual(response.status_code, 202)
        self.activate(self.activation_token)
        self.api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
        org_a = self.user_org(email)["org_id"]
        with self.db.owner() as cur:
            org_b = provisioning.create_organization(cur, name="Synthetic Context B")["id"]
            user_b = provisioning.create_user(cur, email=f"context-b-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=org_b, user_id=user_b, role="owner")
            cur.execute("""INSERT INTO candidate_profiles(org_id,display_name,data,is_synthetic)
                           VALUES(%s,'Synthetic A row','{}',true) RETURNING id""", (org_a,))
            row_a = cur.fetchone()["id"]
            cur.execute("""INSERT INTO candidate_profiles(org_id,display_name,data,is_synthetic)
                           VALUES(%s,'Synthetic B row','{}',true) RETURNING id""", (org_b,))
            row_b = cur.fetchone()["id"]
        session_hash = session_digest(self.api.cookies.get("session"))
        from backend.app.db import SessionGrant, TenantRequired
        grant_a = SessionGrant(session_hash=session_hash, org_id=org_a)
        with self.db.tenant(org_a, grant_a) as cur:
            cur.execute("SELECT session_user AS login,current_user AS effective")
            self.assertEqual(cur.fetchone(), {"login": "jobsearch_app_login", "effective": "jobsearch_app"})
            # The retired GUCs are attacker-controlled and have no effect.
            cur.execute("SELECT set_config('app.org_id',%s,true)", (str(org_b),))
            cur.execute("SELECT set_config('app.tenant_context',%s,true)", (str(uuid.uuid4()),))
            cur.execute("SELECT app_current_org() AS org_id")
            self.assertEqual(cur.fetchone()["org_id"], org_a)
            cur.execute("SELECT count(*) AS n FROM candidate_profiles WHERE id=%s", (row_a,))
            self.assertEqual(cur.fetchone()["n"], 1)
            cur.execute("SELECT count(*) AS n FROM candidate_profiles WHERE id=%s", (row_b,))
            self.assertEqual(cur.fetchone()["n"], 0)
            cur.execute("SAVEPOINT denied_context_issue")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT auth_issue_tenant_context(%s,%s,pg_backend_pid(),pg_current_xact_id())",
                            (session_hash, org_b))
            cur.execute("ROLLBACK TO SAVEPOINT denied_context_issue")
            cur.execute("RELEASE SAVEPOINT denied_context_issue")
            cur.execute("SAVEPOINT denied_context_read")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT * FROM auth_tenant_contexts")
            cur.execute("ROLLBACK TO SAVEPOINT denied_context_read")
        # A user's session never yields another organization, whatever grant is presented.
        with self.assertRaises(TenantRequired):
            with self.db.tenant(org_b, SessionGrant(session_hash=session_hash, org_id=org_b)):
                pass
        with self.assertRaises(TenantRequired):
            with self.db.tenant(org_b, grant_a):
                pass
        # No tenant capability at all: nothing is visible.
        with self.db.app() as cur:
            cur.execute("SELECT count(*) AS n FROM candidate_profiles")
            self.assertEqual(cur.fetchone()["n"], 0)

    def test_api_and_worker_fail_closed_for_wrong_database_login(self):
        from backend.app.db import Database
        from backend.app.worker import main as worker_main
        auth_dsn = self.dsn.replace("user=postgres", "user=jobsearch_auth_login")
        with self.assertRaisesRegex(RuntimeError, "must authenticate as jobsearch_app_login"):
            Database(self.dsn, auth_dsn=auth_dsn, verify_logins=True)
        app_env = {"BACKEND_ENV": "development", "BACKEND_DEV_AUTH": "1",
                   "APP_DATABASE_URL": self.dsn, "AUTH_DATABASE_URL": auth_dsn,
                   "WORKER_DATABASE_URL": self.dsn.replace("user=postgres", "user=jobsearch_worker_login")}
        with patch.dict(os.environ, app_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "must authenticate as jobsearch_app_login"):
                api_module._from_environment()
            with self.assertRaisesRegex(RuntimeError, "must authenticate as jobsearch_app_login"):
                worker_main(["--once"])

        # RESET ROLE returns to the checked, unprivileged session login, not to a
        # migration owner or superuser; that login has no direct tenant privileges.
        with self.db.app() as cur:
            cur.execute("RESET ROLE")
            cur.execute("SELECT session_user AS login,current_user AS effective")
            self.assertEqual(cur.fetchone(), {"login": "jobsearch_app_login", "effective": "jobsearch_app_login"})
            cur.execute("SAVEPOINT reset_role_no_privileges")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT count(*) FROM candidate_profiles")
            cur.execute("ROLLBACK TO SAVEPOINT reset_role_no_privileges")

    def test_legitimate_authentication_role_can_issue_session_and_oidc_owner(self):
        email, response = self.register()
        self.assertEqual((response.status_code, response.json()), (202, {"status": "accepted"}))
        self.assertEqual(self.activate(self.activation_token).status_code, 200)
        login = self.api.post("/api/v1/auth/login", json={
            "email": email, "password": "synthetic-password-123"})
        self.assertEqual(login.status_code, 200, login.text)
        with self.db.owner() as cur:
            cur.execute("SELECT count(*) AS n FROM auth_sessions")
            self.assertGreaterEqual(cur.fetchone()["n"], 1)
        # OIDC provisioning is exercised through the trusted callback in the
        # mocked provider tests below; direct calls require this separate role.
        with self.db.auth() as cur:
            cur.execute("SELECT session_user AS login")
            self.assertEqual(cur.fetchone()["login"], "jobsearch_auth_login")
            cur.execute("SELECT * FROM auth_oidc_identity(%s,%s,%s,%s)", (
                "https://mock-idp.example.test", str(uuid.uuid4()),
                f"oidc-{uuid.uuid4()}@example.test", "Synthetic OIDC"))
            oidc_user = cur.fetchone()["user_id"]
        with self.db.owner() as cur:
            cur.execute("SELECT role FROM organization_members WHERE user_id=%s", (oidc_user,))
            self.assertEqual(cur.fetchone()["role"], "owner")

    def test_argon2_hash_and_verification(self):
        encoded = hash_password("synthetic-password-123")
        self.assertTrue(encoded.startswith("$argon2id$"))
        self.assertTrue(verify_password(encoded, "synthetic-password-123"))
        self.assertFalse(verify_password(encoded, "wrong-password"))
        self.assertFalse(verify_password("not-a-hash", "anything"))

    def test_registration_activation_and_duplicate_protection(self):
        email, response = self.register()
        self.assertEqual((response.status_code, response.json()), (202, {"status": "accepted"}))
        user_id = self.user_id(email)
        self.assertEqual(self.api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"}).status_code, 401)
        bad_password = self.api.post("/api/v1/auth/login", json={"email": email, "password": "wrong-password"})
        self.assertEqual((bad_password.status_code, bad_password.json()["error"]["code"]), (401, "invalid_credentials"))
        activated = self.activate(self.activation_token)
        self.assertEqual(activated.status_code, 200)
        self.assertEqual(activated.json()["organization_id"], str(self.user_org(email)["org_id"]))
        self.assertEqual(self.activate(self.activation_token).status_code, 400)
        duplicate = self.api.post("/api/v1/auth/register", json={
            "email": email.upper(), "display_name": "Duplicate", "password": "synthetic-password-123",
        })
        self.assertEqual((duplicate.status_code, duplicate.json()), (response.status_code, response.json()))
        self.assertEqual(self.user_org(email)["id"], user_id)
        self.api.cookies.clear()
        with patch.dict(os.environ, {"BACKEND_ENV": "production"}):
            secure_api = TestClient(create_app(self.db, authenticator=SessionAuthenticator()), raise_server_exceptions=False)
            refused = secure_api.post("/api/v1/auth/register", json={"email": f"prod-{uuid.uuid4()}@example.test",
                "display_name": "Synthetic", "password": "synthetic-password-123"})
            self.assertEqual(refused.status_code, 503)
            secure = secure_api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
            self.assertEqual(secure.status_code, 200, secure.text)
            self.assertTrue(any("secure" in c.lower() for c in secure.headers.get_list("set-cookie")))
            self.assertTrue(any("httponly" in c.lower() for c in secure.headers.get_list("set-cookie")))

    def test_login_cookie_storage_expiry_and_revocation(self):
        email, response = self.register()
        self.activate(self.activation_token)
        login = self.api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
        self.assertEqual(login.status_code, 200, login.text)
        session = self.api.cookies.get("session")
        csrf = self.api.cookies.get("csrf_token")
        self.assertTrue(session and csrf)
        relogin = self.api.post("/api/v1/auth/login", headers={
            "origin": "http://testserver", "x-csrf-token": csrf,
        }, json={"email": email, "password": "synthetic-password-123"})
        self.assertEqual(relogin.status_code, 200, relogin.text)
        self.assertNotEqual(self.api.cookies.get("session"), session)
        with self.db.owner() as cur:
            cur.execute("SELECT revoked_at FROM auth_sessions WHERE token_hash=%s", (session_digest(session),))
            self.assertIsNotNone(cur.fetchone()["revoked_at"])
        session = self.api.cookies.get("session")
        csrf = self.api.cookies.get("csrf_token")
        header = login.headers.get_list("set-cookie")
        self.assertTrue(any("httponly" in c.lower() and "samesite=lax" in c.lower() for c in header))
        with self.db.owner() as cur:
            cur.execute("SELECT token_hash,csrf_hash FROM auth_sessions WHERE token_hash=%s", (session_digest(session),))
            row = cur.fetchone()
        self.assertEqual(row["token_hash"], session_digest(session))
        self.assertEqual(row["csrf_hash"], session_digest(csrf))
        self.assertNotEqual(row["token_hash"], session)
        org = self.user_org(email)["org_id"]
        self.assertEqual(self.api.get("/api/v1/me", headers={"x-organization-id": str(org)}).status_code, 200)
        self.assertEqual(self.api.post("/api/v1/auth/logout", headers={"origin": "http://testserver"}).status_code, 403)
        logout = self.api.post("/api/v1/auth/logout", headers={
            "origin": "http://testserver", "x-csrf-token": csrf,
        })
        self.assertEqual(logout.status_code, 200, logout.text)
        self.assertIsNone(self.api.cookies.get("session"))
        with self.db.owner() as cur:
            cur.execute("SELECT revoked_at FROM auth_sessions WHERE token_hash=%s", (session_digest(session),))
            self.assertIsNotNone(cur.fetchone()["revoked_at"])

        second = self.api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
        token = self.api.cookies.get("session")
        with self.db.owner() as cur:
            cur.execute("UPDATE auth_sessions SET expires_at=now()-interval '1 second' WHERE token_hash=%s", (session_digest(token),))
        self.assertEqual(self.api.get("/api/v1/me", headers={"x-organization-id": str(org)}).status_code, 401)
        old_csrf = self.api.cookies.get("csrf_token")
        reauthenticated = self.api.post("/api/v1/auth/login", headers={
            "origin": "http://testserver", "x-csrf-token": old_csrf,
        }, json={"email": email, "password": "synthetic-password-123"})
        self.assertEqual(reauthenticated.status_code, 200, reauthenticated.text)
        self.assertNotEqual(self.api.cookies.get("session"), token)

    def test_invalid_login_is_generic_and_rate_limited_across_workers(self):
        email = f"absent-{uuid.uuid4()}@example.test"
        first = self.api.post("/api/v1/auth/login", json={"email": email, "password": "bad-password"})
        self.assertEqual((first.status_code, first.json()["error"]["code"]), (401, "invalid_credentials"))
        for _ in range(9):
            self.assertEqual(self.api.post("/api/v1/auth/login", json={"email": email, "password": "bad-password"}).status_code, 401)
        self.assertEqual(self.api.post("/api/v1/auth/login", json={"email": email, "password": "bad-password"}).status_code, 429)
        limiter = PostgresLoginLimiter(self.db, limit=3, window=1)
        key = hashlib.sha256(f"parallel:{uuid.uuid4()}".encode()).hexdigest()
        barrier = __import__("threading").Barrier(8)
        results = []
        def attempt():
            barrier.wait()
            results.append(limiter.allow((key,)))
        threads = [__import__("threading").Thread(target=attempt) for _ in range(8)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(sum(results), 3)
        time.sleep(1.05)
        self.assertTrue(limiter.allow((key,)))

    def test_csrf_token_is_bound_to_the_session(self):
        email, response = self.register()
        self.activate(self.activation_token)
        self.api.post("/api/v1/auth/login", json={"email": email, "password": "synthetic-password-123"})
        org = self.user_org(email)["org_id"]
        profile_data = {"display_name": "Synthetic", "data": {}, "is_synthetic": True}
        headers = {"origin": "http://testserver", "x-organization-id": str(org), "x-csrf-token": "wrong"}
        self.assertEqual(self.api.post("/api/v1/candidate-profiles", headers=headers, json=profile_data).status_code, 403)
        headers["x-csrf-token"] = self.api.cookies.get("csrf_token")
        self.assertEqual(self.api.post("/api/v1/candidate-profiles", headers=headers, json=profile_data).status_code, 201)

    def test_only_the_configured_website_origin_may_call_with_cookies(self):
        site, evil = "https://www.example.test", "https://www.example.test.evil.test"
        api = TestClient(create_app(self.db, authenticator=SessionAuthenticator(), environment="test",
                                    password_registration=True, web_origin=site), raise_server_exceptions=False)
        self.assertEqual(api.get("/api/v1/auth/csrf", headers={"origin": site}).status_code, 401)
        email, _ = self.register()
        self.activate(self.activation_token)
        login = api.post("/api/v1/auth/login", headers={"origin": site},
                         json={"email": email, "password": "synthetic-password-123"})
        self.assertEqual(login.headers["access-control-allow-origin"], site)
        self.assertTrue(all("samesite=lax" in c.lower() for c in login.headers.get_list("set-cookie")))
        answer = api.get("/api/v1/auth/csrf", headers={"origin": site})
        self.assertEqual(answer.headers["cache-control"], "no-store")
        token = answer.json()["csrf_token"]
        self.assertEqual(token, api.cookies.get("csrf_token"))
        self.assertNotIn("access-control-allow-origin", api.get("/api/v1/auth/csrf", headers={"origin": evil}).headers)
        org = {"x-organization-id": str(self.user_org(email)["org_id"])}
        run = lambda origin, csrf: api.post("/api/v1/agent/runs", json={"goal": "AI roles in Dubai"}, headers={
            **org, "origin": origin, "x-csrf-token": csrf})
        self.assertEqual((run(site, token).status_code, run(site, token).json()["error"]["code"]), (409, "profile_required"))
        saved = api.post("/api/v1/candidate-profiles", headers={**org, "origin": site, "x-csrf-token": token}, json={
            "display_name": "Synthetic", "data": {"skills": ["AI strategy"], "years": 5}, "is_synthetic": True})
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(run(site, token).status_code, 200)
        refused = run(site, "wrong")
        self.assertEqual((refused.status_code, refused.headers["access-control-allow-origin"]), (403, site))
        for origin in (evil, "http://www.example.test", "null", ""):
            self.assertEqual(run(origin, token).status_code, 403, origin)
        preflight = lambda origin: api.options("/api/v1/agent/runs", headers={
            "origin": origin, "access-control-request-method": "POST",
            "access-control-request-headers": "content-type,x-csrf-token,x-organization-id"})
        self.assertEqual(preflight(site).status_code, 200)
        self.assertEqual(preflight(evil).status_code, 400)
        # Not configured: the website origin is refused like any other.
        self.api.cookies.update(api.cookies)
        plain = self.api.post("/api/v1/agent/runs", json={}, headers={**org, "origin": site, "x-csrf-token": token})
        self.assertEqual(plain.status_code, 403)
        self.assertNotIn("access-control-allow-origin", plain.headers)
        self.assertEqual(api.post("/api/v1/auth/logout", headers={"origin": site, "x-csrf-token": token}).status_code, 200)

    def test_website_origin_must_be_one_exact_https_origin(self):
        from backend.api.auth import trusted_web_origin
        self.assertIsNone(trusted_web_origin("", "production"))
        self.assertEqual(trusted_web_origin("https://www.example.test", "production"), "https://www.example.test")
        self.assertEqual(trusted_web_origin("http://localhost:4321", "development"), "http://localhost:4321")
        for bad in ("*", "https://*.example.test", "https://a.test,https://b.test", "https://a.test/", "https://u@a.test",
                    "null", "http://www.example.test"):
            with self.assertRaises(AuthConfigError, msg=bad):
                trusted_web_origin(bad, "production")

    def test_expired_session_cookie_does_not_block_login_but_still_requires_csrf(self):
        email, _ = self.register()
        self.activate(self.activation_token)
        self.api.cookies.set("session", "synthetic-expired-session", domain="testserver", path="/api/v1")
        self.api.cookies.set("csrf_token", "synthetic-expired-csrf", domain="testserver", path="/api/v1")
        headers = {"origin": "http://testserver", "x-csrf-token": "synthetic-expired-csrf"}
        response = self.api.post("/api/v1/auth/login", headers=headers, json={
            "email": email, "password": "synthetic-password-123",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(any(value.startswith("session=") for value in response.headers.get_list("set-cookie")))

        self.api.cookies.set("session", "another-expired-session", domain="testserver", path="/api/v1")
        blocked = self.api.post("/api/v1/auth/login", headers={"origin": "http://testserver"}, json={
            "email": email, "password": "synthetic-password-123",
        })
        self.assertEqual(blocked.status_code, 403)

    def test_csrf_endpoint_clears_only_dead_session_cookies(self):
        """A website on another host cannot clear these cookies, and a revoked session's would block its next sign-in."""
        email, _ = self.register()
        self.activate(self.activation_token)
        site = {"origin": "http://testserver"}
        sign_in = lambda: self.api.post("/api/v1/auth/login", headers=site,
                                        json={"email": email, "password": "synthetic-password-123"}).status_code
        self.assertEqual(sign_in(), 200)
        live_session = self.api.cookies.get("session", path="/api/v1")

        # A live session with a wrong CSRF cookie is refused, and stays signed in.
        csrf = self.api.cookies.get("csrf_token", path="/api/v1")
        mismatch = self.api.get("/api/v1/auth/csrf", headers={"cookie": f"session={live_session}; csrf_token=wrong"})
        self.assertEqual((mismatch.status_code, mismatch.headers.get_list("set-cookie")), (401, []))

        with self.db.owner() as cur:
            cur.execute("UPDATE auth_sessions SET revoked_at = now()")
        self.assertEqual(sign_in(), 403)  # the guard itself is unchanged
        dead = self.api.get("/api/v1/auth/csrf", headers=site)
        self.assertEqual(dead.status_code, 401)
        self.assertEqual([c.split("=")[0] for c in dead.headers.get_list("set-cookie")], ["session", "csrf_token"])
        self.assertNotIn(csrf, dead.text)
        self.assertEqual(sign_in(), 200)

    def test_rate_limit_storage_failure_fails_closed(self):
        class BrokenDatabase:
            @contextmanager
            def app(self):
                raise RuntimeError("storage unavailable")
                yield
        broken = TestClient(create_app(BrokenDatabase(), authenticator=SessionAuthenticator(), environment="test"),
                            raise_server_exceptions=False)
        response = broken.post("/api/v1/auth/login", json={"email": "synthetic@example.test", "password": "bad"})
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "authentication_unavailable"))

    def test_role_matrix_platform_admin_and_tenant_isolation(self):
        with self.db.owner() as cur:
            org_a = provisioning.create_organization(cur, name="Synthetic A")["id"]
            org_b = provisioning.create_organization(cur, name="Synthetic B")["id"]
            users = {}
            for role, member_role in (("candidate", "member"), ("recruiter", "member"),
                                      ("organization_admin", "admin"), ("candidate", "viewer")):
                uid = provisioning.create_user(cur, email=f"{role}-{uuid.uuid4()}@example.test")["id"]
                provisioning.add_member(cur, org_id=org_a, user_id=uid, role=member_role)
                cur.execute("UPDATE organization_members SET app_role=%s WHERE org_id=%s AND user_id=%s", (role, org_a, uid))
                users[(role, member_role)] = uid
            other = provisioning.create_user(cur, email=f"other-{uuid.uuid4()}@example.test")["id"]
            provisioning.add_member(cur, org_id=org_b, user_id=other, role="owner")
            cur.execute("INSERT INTO platform_administrators(user_id) VALUES(%s)", (users[("organization_admin", "admin")],))
        api = TestClient(create_app(self.db, environment="test", authenticator=DevHeaderAuthenticator(
                             environ={"BACKEND_DEV_AUTH": "1", "BACKEND_ENV": "test"})),
                         raise_server_exceptions=False)
        candidate = users[("candidate", "member")]
        recruiter = users[("recruiter", "member")]
        orgadmin = users[("organization_admin", "admin")]
        h = lambda uid: {"x-dev-user-id": str(uid), "x-organization-id": str(org_a)}
        source = {"kind": "manual", "name": "Synthetic source"}
        self.assertEqual(api.post("/api/v1/job-sources", headers=h(candidate), json=source).status_code, 403)
        self.assertEqual(api.post("/api/v1/job-sources", headers=h(recruiter), json=source).status_code, 201)
        profile = {"display_name": "Synthetic", "data": {}, "is_synthetic": True}
        self.assertEqual(api.post("/api/v1/candidate-profiles", headers=h(recruiter), json=profile).status_code, 403)
        made = api.post("/api/v1/candidate-profiles", headers=h(candidate), json=profile)
        self.assertEqual(made.status_code, 201, made.text)
        cross = api.get(f"/api/v1/candidate-profiles/{made.json()['id']}", headers={
            "x-dev-user-id": str(other), "x-organization-id": str(org_b),
        })
        self.assertEqual(cross.status_code, 404)
        from backend.app.db import SessionGrant
        other_session = session_digest(new_session_token())
        with self.db.owner() as cur:
            cur.execute("INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at) "
                        "VALUES(%s,%s,%s,now()+interval '1 hour')", (other_session, other, session_digest("csrf")))
        with self.db.tenant(org_b, SessionGrant(session_hash=other_session, org_id=org_b)) as cur:
            cur.execute("SELECT id FROM candidate_profiles WHERE id=%s", (made.json()["id"],))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(api.get("/api/v1/platform/admin", headers=h(orgadmin)).status_code, 200)
        self.assertEqual(api.get(f"/api/v1/candidate-profiles/{made.json()['id']}", headers=h(recruiter)).status_code, 403)
        self.assertEqual(api.get(f"/api/v1/candidate-profiles/{made.json()['id']}", headers=h(candidate)).status_code, 200)
        target = users[("candidate", "member")]
        changed = api.post(f"/api/v1/organizations/{org_a}/members/{target}/role", headers=h(orgadmin), json={"role": "recruiter"})
        self.assertEqual(changed.status_code, 200, changed.text)
        with self.db.owner() as cur:
            cur.execute("SELECT app_role FROM organization_members WHERE org_id=%s AND user_id=%s", (org_a, target))
            self.assertEqual(cur.fetchone()["app_role"], "recruiter")
        viewer = users[("candidate", "viewer")]
        self.assertEqual(api.post("/api/v1/candidate-profiles", headers=h(viewer), json=profile).status_code, 403)

        session_raw = "synthetic-session-for-deactivation"
        with self.db.owner() as cur:
            cur.execute("INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at) VALUES(%s,%s,%s,now()+interval '1 hour')",
                        (session_digest(session_raw), target, session_digest("csrf")))
        deactivated = api.post(f"/api/v1/platform/users/{target}/status", headers=h(orgadmin), json={"status": "disabled"})
        self.assertEqual(deactivated.status_code, 200, deactivated.text)
        with self.db.owner() as cur:
            cur.execute("SELECT status FROM users WHERE id=%s", (target,))
            self.assertEqual(cur.fetchone()["status"], "disabled")
            cur.execute("SELECT revoked_at FROM auth_sessions WHERE token_hash=%s", (session_digest(session_raw),))
            self.assertIsNotNone(cur.fetchone()["revoked_at"])

    def test_production_rejects_development_authentication(self):
        with self.assertRaises(Exception):
            DevHeaderAuthenticator(environ={"BACKEND_DEV_AUTH": "1", "BACKEND_ENV": "production"})
        with patch.dict(os.environ, {"BACKEND_ENV": "production", "BACKEND_DEV_AUTH": "1",
                                     "DATABASE_URL": "unused"}, clear=True):
            with self.assertRaises(RuntimeError):
                api_module._from_environment()

    def test_production_needs_no_identity_provider_and_oidc_stays_optional(self):
        # Email/password is the production sign-in: no OIDC variable is needed, the OIDC
        # routes answer 404, and development header authentication is still refused.
        env = {"BACKEND_ENV": "production", "BACKEND_RATE_LIMIT_SECRET": "x" * 40,
               "APP_DATABASE_URL": "unused-app", "AUTH_DATABASE_URL": "unused-auth"}
        with patch.dict(os.environ, env, clear=True), patch("backend.app.db.Database", return_value=object()):
            plain = api_module._from_environment()
        self.assertEqual(TestClient(plain).get("/api/v1/auth/oidc/start").status_code, 404)
        env = {"BACKEND_ENV": "production", "BACKEND_RATE_LIMIT_SECRET": "x" * 40,
               "DATABASE_URL": "unused", "OIDC_ISSUER": "https://mock-idp.example.test",
               "OIDC_CLIENT_ID": "synthetic-client", "OIDC_CLIENT_SECRET": "synthetic-secret",
               "OIDC_REDIRECT_URI": "https://app.example.test/api/v1/auth/oidc/callback",
               "OIDC_AUTHORIZATION_ENDPOINT": "https://mock-idp.example.test/authorize",
               "OIDC_TOKEN_ENDPOINT": "https://mock-idp.example.test/token",
               "OIDC_JWKS_URI": "https://mock-idp.example.test/jwks"}
        env.update({"APP_DATABASE_URL": "unused-app", "AUTH_DATABASE_URL": "unused-auth"})
        with patch.dict(os.environ, env, clear=True), patch("backend.app.db.Database", return_value=object()):
            configured = api_module._from_environment()
        self.assertTrue(any(route.path == "/api/v1/auth/oidc/start" for route in configured.routes))
        with self.assertRaises(AuthConfigError):
            OIDCAuthenticator(issuer="http://insecure.example.test", client_id="client", client_secret="secret",
                redirect_uri="http://app.example.test/callback", authorization_endpoint="http://idp/authorize",
                token_endpoint="http://idp/token", jwks_uri="http://idp/jwks",
                environ={"BACKEND_ENV": "production"})

    def test_oidc_offline_signature_issuer_audience_state_nonce_and_linking(self):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key = jwk.import_key(private, "RSA", {"kid": "offline-kid", "use": "sig", "alg": "RS256"})
        jwks = {"keys": [key.as_dict(is_private=False)]}
        issuer = "https://offline-idp.example.test"
        urls = {"metadata": "https://offline-idp.example.test/.well-known/openid-configuration",
                "authorize": "https://offline-idp.example.test/authorize",
                "token": "https://offline-idp.example.test/token", "jwks": "https://offline-idp.example.test/keys"}
        minted = {}
        metadata = {"issuer": issuer, "authorization_endpoint": urls["authorize"],
                    "token_endpoint": urls["token"], "jwks_uri": urls["jwks"]}
        def handler(request):
            if request.url.path.endswith("openid-configuration"):
                return httpx.Response(200, json=metadata)
            if request.url.path == "/keys":
                return httpx.Response(200, json=jwks)
            if request.url.path == "/token":
                return httpx.Response(200, json={"id_token": minted["token"]})
            return httpx.Response(404)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        oidc = OIDCAuthenticator(issuer=issuer, client_id="offline-client", client_secret="fake-secret",
            redirect_uri="http://testserver/api/v1/auth/oidc/callback", authorization_endpoint=urls["authorize"],
            token_endpoint=urls["token"], jwks_uri=urls["jwks"], httpx_client=client,
            environ={"BACKEND_ENV": "test"})  # the http:// test redirect URI is allowed only in test
        app = TestClient(create_app(self.db, authenticator=oidc, environment="test"), raise_server_exceptions=False)
        start = app.get("/api/v1/auth/oidc/start", follow_redirects=False)
        q = parse_qs(urlparse(start.headers["location"]).query)
        self.assertTrue(q.get("state") and q.get("nonce"))
        self.assertTrue(q.get("code_challenge") and q.get("code_challenge_method") == ["S256"])
        now = int(time.time())
        base_claims = {
            "iss": issuer, "sub": f"offline-{uuid.uuid4()}", "aud": "offline-client", "iat": now,
            "exp": now + 300, "nonce": q["nonce"][0], "email": f"oidc-{uuid.uuid4()}@example.test",
            "email_verified": True, "name": "Offline Synthetic",
        }
        minted["token"] = jwt.encode({"alg": "RS256", "kid": "offline-kid"}, base_claims, key)
        callback = app.get("/api/v1/auth/oidc/callback", params={"state": q["state"][0], "code": "offline-code"}, follow_redirects=False)
        self.assertEqual(callback.status_code, 200, callback.text)
        with self.db.owner() as cur:
            cur.execute("SELECT count(*) FROM oidc_identities WHERE issuer=%s", (issuer,))
            self.assertGreaterEqual(cur.fetchone()["count"], 1)
        # State is one-use, and the signature verifier rejects an altered token.
        replay = app.get("/api/v1/auth/oidc/callback", params={"state": q["state"][0], "code": "offline-code"}, follow_redirects=False)
        self.assertEqual(replay.status_code, 400)

        def callback_with_claims(**overrides):
            flow = app.get("/api/v1/auth/oidc/start", follow_redirects=False)
            params = parse_qs(urlparse(flow.headers["location"]).query)
            claims = {**base_claims, "sub": f"offline-{uuid.uuid4()}", "nonce": params["nonce"][0],
                      "email": f"oidc-{uuid.uuid4()}@example.test", **overrides}
            minted["token"] = jwt.encode({"alg": "RS256", "kid": "offline-kid"}, claims, key)
            return app.get("/api/v1/auth/oidc/callback", params={"state": params["state"][0], "code": "offline-code"}, follow_redirects=False)

        self.assertEqual(callback_with_claims(iss="https://wrong-issuer.example.test").status_code, 401)
        self.assertEqual(callback_with_claims(aud="wrong-client").status_code, 401)
        self.assertEqual(callback_with_claims(azp="wrong-client").status_code, 401)
        self.assertEqual(callback_with_claims(azp="offline-client").status_code, 200)
        self.assertEqual(callback_with_claims().status_code, 200)  # absent azp is valid for one audience
        self.assertEqual(callback_with_claims(aud=["offline-client", "other-client"],
                                              azp="offline-client").status_code, 200)
        self.assertEqual(callback_with_claims(aud=["offline-client", "other-client"],
                                              azp="wrong-client").status_code, 401)
        self.assertEqual(callback_with_claims(nonce="wrong-nonce").status_code, 401)
        self.assertEqual(callback_with_claims(nbf=int(time.time()) + 600).status_code, 401)
        collision_email = f"collision-{uuid.uuid4()}@example.test"
        _, pending_user = self.register(collision_email)
        duplicate_user = self.api.post("/api/v1/auth/register", json={"email": collision_email.upper(),
            "display_name": "Duplicate synthetic collision", "password": "synthetic-password-123"})
        self.assertEqual((pending_user.status_code, pending_user.json()), (202, {"status": "accepted"}))
        self.assertEqual((duplicate_user.status_code, duplicate_user.json()),
                         (pending_user.status_code, pending_user.json()))
        # L-4: a verified identity replaces a never-activated registration (its password
        # hash and activation token are discarded, never linked) ...
        pending_token = self.activation_token
        replaced = callback_with_claims(email=collision_email)
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual(self.activate(pending_token).status_code, 400)
        squatter_login = self.api.post("/api/v1/auth/login", json={"email": collision_email,
                                                                   "password": "synthetic-password-123"})
        self.assertEqual(squatter_login.status_code, 401)
        with self.db.owner() as cur:
            cur.execute("""SELECT u.status, c.password_hash FROM users u JOIN user_credentials c ON c.user_id=u.id
                           WHERE lower(u.email)=lower(%s)""", (collision_email,))
            self.assertEqual(dict(cur.fetchone()), {"status": "active", "password_hash": "!oidc!"})
        # ... while an activated account is never taken over or linked, and the refusal
        # is indistinguishable from any other unverifiable identity response.
        active_email, _ = self.register()
        self.assertEqual(self.activate(self.activation_token).status_code, 200)
        taken = callback_with_claims(email=active_email.upper())
        wrong_nonce = callback_with_claims(nonce="another-wrong-nonce")
        self.assertEqual((taken.status_code, taken.json()), (wrong_nonce.status_code, wrong_nonce.json()))
        self.assertEqual(taken.status_code, 401)
        with self.db.owner() as cur:
            cur.execute("""SELECT count(*) AS n FROM oidc_identities oi JOIN users u ON u.id=oi.user_id
                           WHERE lower(u.email)=lower(%s)""", (active_email,))
            self.assertEqual(cur.fetchone()["n"], 0)
        disabled_email, _ = self.register()
        self.activate(self.activation_token)
        with self.db.owner() as cur:  # an administrator-disabled account is not "pending"
            cur.execute("UPDATE users SET status='disabled' WHERE lower(email)=lower(%s)", (disabled_email,))
        self.assertEqual(callback_with_claims(email=disabled_email).status_code, 401)
        bad_flow = app.get("/api/v1/auth/oidc/start", follow_redirects=False)
        bad_params = parse_qs(urlparse(bad_flow.headers["location"]).query)
        minted["token"] = minted["token"][:-3] + "bad"
        invalid = app.get("/api/v1/auth/oidc/callback", params={"state": bad_params["state"][0], "code": "offline-code"}, follow_redirects=False)
        self.assertEqual(invalid.status_code, 401)
        metadata["issuer"] = "https://wrong-issuer.example.test"
        self.assertEqual(callback_with_claims().status_code, 401)
        import anyio
        anyio.run(client.aclose)


class FakeMailer:
    """Records messages instead of sending them; can be told to fail."""

    def __init__(self):
        self.sent, self.fail = [], False

    def send(self, message):
        if self.fail:
            raise mail.MailError("email delivery failed")
        self.sent.append(message)

    def link_token(self, message) -> str:
        marker = "https://api.example.test/api/v1/auth/verify#token="
        line = next(x for x in message.text.splitlines() if x.startswith(marker))
        return line[len(marker):]


@unittest.skipUnless(DEPS, "requires authentication dependencies and PostgreSQL binaries")
class VerifiedRegistrationTests(unittest.TestCase):
    """Production email/password registration: an account is activated only through a link
    delivered to its own address."""

    PASSWORD = "synthetic-password-123"

    @classmethod
    def setUpClass(cls):
        cls.pg = ephemeral.EphemeralPostgres().start()
        cls.addClassCleanup(cls.pg.stop)
        cls.dsn = cls.pg.create_database("verified_registration")
        conn = psycopg.connect(cls.dsn)
        migrate.migrate(conn)
        conn.close()
        cls.db = Database(cls.dsn.replace("user=postgres", "user=jobsearch_app_login"),
                          auth_dsn=cls.dsn.replace("user=postgres", "user=jobsearch_auth_login"),
                          owner_dsn=cls.dsn, maxconn=8, verify_logins=True)
        cls.addClassCleanup(cls.db.close)

    def setUp(self):
        with self.db.owner() as cur:
            cur.execute("DELETE FROM auth_login_attempts")
        self.mailer = FakeMailer()
        self.api = self.client()

    def client(self, **kwargs):
        app = create_app(self.db, authenticator=SessionAuthenticator(), environment="production",
                         password_registration=True, mailer=self.mailer,
                         public_url="https://api.example.test", **kwargs)
        return TestClient(app, raise_server_exceptions=False)

    def register(self, email, password=None, name="Synthetic Person"):
        return self.api.post("/api/v1/auth/register", json={
            "email": email, "display_name": name, "password": password or self.PASSWORD})

    def login(self, email, password=None):
        return self.api.post("/api/v1/auth/login", json={"email": email, "password": password or self.PASSWORD})

    def count_users(self, email):
        with self.db.owner() as cur:
            cur.execute("SELECT count(*) AS n FROM users WHERE email=%s", (email.lower(),))
            return cur.fetchone()["n"]

    def test_register_verify_by_email_then_sign_in(self):
        email = f"Person.{uuid.uuid4().hex[:8]}@Gmail.com"
        response = self.register(email)
        self.assertEqual((response.status_code, response.json()), (202, {"status": "accepted"}))
        self.assertEqual(len(self.mailer.sent), 1)
        message = self.mailer.sent[0]
        self.assertEqual(message.to, email.lower())
        token = self.mailer.link_token(message)
        self.assertNotIn(token, response.text)
        self.assertEqual(self.login(email).status_code, 401)  # not before the address is confirmed

        page = self.api.get("/api/v1/auth/verify")
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        csp = page.headers["content-security-policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'sha256-", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertEqual(page.headers["cache-control"], "no-store")

        activated = self.api.post("/api/v1/auth/activate", json={"token": token})
        self.assertEqual(activated.status_code, 200, activated.text)
        self.assertEqual(self.api.post("/api/v1/auth/activate", json={"token": token}).status_code, 400)
        signed_in = self.login(email)
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        orgs = signed_in.json()["organizations"]
        self.assertEqual([(o["membership_role"], o["application_role"]) for o in orgs], [("owner", "candidate")])
        cookies = signed_in.headers.get_list("set-cookie")
        self.assertTrue(all("secure" in c.lower() for c in cookies))
        self.assertTrue(any(c.startswith("session=") and "httponly" in c.lower() for c in cookies))

    def test_existing_addresses_get_the_same_answer_and_one_email(self):
        email = f"existing-{uuid.uuid4().hex[:8]}@example.test"
        first = self.register(email)
        first_token = self.mailer.link_token(self.mailer.sent[-1])
        # Registering again before verifying: a new link, the first link dies, the first password stays.
        again = self.register(email.upper(), password="a-different-password-456", name="Someone Else")
        self.assertEqual((again.status_code, again.json()), (first.status_code, first.json()))
        self.assertEqual(len(self.mailer.sent), 2)
        second_token = self.mailer.link_token(self.mailer.sent[-1])
        self.assertNotEqual(first_token, second_token)
        self.assertEqual(self.api.post("/api/v1/auth/activate", json={"token": first_token}).status_code, 400)
        self.assertEqual(self.api.post("/api/v1/auth/activate", json={"token": second_token}).status_code, 200)
        self.assertEqual(self.login(email, "a-different-password-456").status_code, 401)
        self.assertEqual(self.login(email).status_code, 200)
        # Registering an active address: same answer, a notice, no link, nothing changed.
        third = self.register(email, password="yet-another-password-789")
        self.assertEqual((third.status_code, third.json()), (first.status_code, first.json()))
        notice = self.mailer.sent[-1]
        self.assertEqual(len(self.mailer.sent), 3)
        self.assertNotIn("#token=", notice.text)
        self.assertIn("already has an active account", notice.text)
        self.assertEqual(self.count_users(email), 1)
        self.assertEqual(self.login(email).status_code, 200)

    def test_failed_delivery_leaves_no_account_behind(self):
        email = f"undelivered-{uuid.uuid4().hex[:8]}@example.test"
        self.mailer.fail = True
        refused = self.register(email)
        self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (503, "email_unavailable"))
        self.assertEqual(self.count_users(email), 0)
        self.mailer.fail = False
        self.assertEqual(self.register(email).status_code, 202)
        self.assertEqual(self.count_users(email), 1)

    def test_registration_is_throttled_per_address_and_per_day(self):
        email = f"busy-{uuid.uuid4().hex[:8]}@example.test"
        codes = [self.register(email).status_code for _ in range(6)]
        self.assertEqual(codes, [202] * 5 + [429])
        self.assertEqual(len(self.mailer.sent), 5)
        with self.db.owner() as cur:
            cur.execute("DELETE FROM auth_login_attempts")
        with patch.dict(os.environ, {"BACKEND_REGISTRATION_DAILY_LIMIT": "2"}):
            api = self.client()
        codes = [api.post("/api/v1/auth/register", json={"email": f"d{i}-{uuid.uuid4().hex[:6]}@example.test",
                 "display_name": "Synthetic", "password": self.PASSWORD}).status_code for i in range(3)]
        self.assertEqual(codes, [202, 202, 429])

    def test_production_registration_needs_email_delivery_and_a_public_url(self):
        body = {"email": f"off-{uuid.uuid4().hex[:8]}@example.test", "display_name": "S", "password": self.PASSWORD}
        for kwargs in ({"mailer": None, "public_url": "https://api.example.test"},
                       {"mailer": self.mailer, "public_url": ""}):
            with self.subTest(kwargs=sorted(k for k, v in kwargs.items() if v)):
                app = create_app(self.db, authenticator=SessionAuthenticator(), environment="production",
                                 password_registration=True, **kwargs)
                response = TestClient(app, raise_server_exceptions=False).post("/api/v1/auth/register", json=body)
                self.assertEqual(response.status_code, 503)
        base = {"BACKEND_ENV": "production", "BACKEND_RATE_LIMIT_SECRET": "x" * 40, "BACKEND_PASSWORD_REGISTRATION": "1",
                "APP_DATABASE_URL": "unused", "AUTH_DATABASE_URL": "unused"}
        email_env = {"EMAIL_PROVIDER": "resend", "RESEND_API_KEY": "re_synthetic", "EMAIL_FROM": "AI Job Search <no-reply@example.test>"}
        cases = (({}, "needs email delivery"),
                 ({**email_env}, "needs email delivery"),  # no BACKEND_PUBLIC_URL
                 ({"EMAIL_PROVIDER": "resend"}, "incomplete email configuration"),
                 ({**email_env, "BACKEND_PUBLIC_URL": "http://api.example.test"}, "must use https"),
                 ({**email_env, "EMAIL_PROVIDER": "smtp", "BACKEND_PUBLIC_URL": "https://api.example.test"}, "EMAIL_PROVIDER"))
        for extra, error in cases:
            with self.subTest(error=error, keys=sorted(extra)), patch.dict(os.environ, {**base, **extra}, clear=True), \
                    patch("backend.app.db.Database", return_value=object()):
                with self.assertRaisesRegex(RuntimeError, error):
                    api_module._from_environment()
        with patch.dict(os.environ, {**base, **email_env, "BACKEND_PUBLIC_URL": "https://api.example.test"}, clear=True), \
                patch("backend.app.db.Database", return_value=object()):
            self.assertTrue(any(r.path == "/api/v1/auth/verify" for r in api_module._from_environment().routes))

    def test_resend_adapter_sends_only_what_it_must_and_reveals_nothing(self):
        calls = []
        mailer = mail.ResendMailer("re_synthetic_key", "AI Job Search <no-reply@example.test>",
                                   post=lambda url, payload, headers: calls.append((url, payload, headers)) or 200)
        message = mail.verification_message("someone@example.test", "<b>Name</b>", "https://api.example.test/x#token=t")
        mailer.send(message)
        url, payload, headers = calls[0]
        self.assertEqual(url, "https://api.resend.com/emails")
        self.assertEqual(payload["to"], ["someone@example.test"])
        self.assertEqual(headers["Authorization"], "Bearer re_synthetic_key")
        self.assertNotIn("<b>Name</b>", payload["html"])  # escaped
        for status in (401, 422, 500):
            failing = mail.ResendMailer("re_synthetic_key", "no-reply@example.test", post=lambda *a, s=status: s)
            with self.assertRaises(mail.MailError) as caught:
                failing.send(message)
            self.assertNotIn("re_synthetic_key", str(caught.exception))
            self.assertNotIn("someone@example.test", str(caught.exception))
        broken = mail.ResendMailer("re_synthetic_key", "no-reply@example.test",
                                   post=lambda *a: (_ for _ in ()).throw(OSError("network down re_synthetic_key")))
        with self.assertRaises(mail.MailError) as caught:
            broken.send(message)
        self.assertNotIn("re_synthetic_key", str(caught.exception))
        with self.assertRaises(mail.MailConfigError):
            mail.ResendMailer("key", "not an address")


if __name__ == "__main__":
    unittest.main()
