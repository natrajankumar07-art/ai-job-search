"""The neon profile end to end through a transaction-mode connection pooler.

Neon's pooled endpoint is PgBouncer in transaction mode: each transaction may run on a
different server connection, and session state does not survive between transactions.
This test runs the API through a local PgBouncer in that mode (two server connections for
every client), against a managed-style cluster migrated by an owner without superuser
rights, with the worker on a direct connection as in production:

  readiness -> verified registration -> sign-in -> CSRF-protected tenant writes ->
  a job processed by the worker -> concurrent requests -> no parameter values in
  pg_stat_activity -> tenant isolation between two accounts.

Skipped when pgbouncer or the PostgreSQL server binaries are not installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import psycopg
    from starlette.testclient import TestClient
    from backend.db import ephemeral, migrate
    from backend.api.app import create_app
    from backend.api.auth import SessionAuthenticator, session_digest
    from backend.app import jobs
    from backend.app.db import Database, SessionGrant
    from backend.app.worker import Worker
    DEPS = ephemeral.available() and shutil.which("pgbouncer") is not None
except ImportError:  # pragma: no cover
    DEPS = False

PG_PORT, POOLER_PORT = 54351, 64321
LOGINS = ("jobsearch_app_login", "jobsearch_auth_login", "jobsearch_worker_login")
PASSWORD = "synthetic-password-123"


class FakeMailer:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)

    def last_token(self) -> str:
        marker = "#token="
        line = next(x for x in self.sent[-1].text.splitlines() if marker in x)
        return line.split(marker, 1)[1]


@unittest.skipUnless(DEPS, "needs pgbouncer, psycopg, starlette and PostgreSQL server binaries")
class PooledNeonProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pg = ephemeral.EphemeralPostgres(port=PG_PORT, managed=True).start()
        cls.addClassCleanup(cls.pg.stop)
        direct = cls.pg.create_database("pooled")
        with psycopg.connect(direct) as conn:
            migrate.migrate(conn, profile="neon")
        cls.direct = direct
        cls.start_pooler()
        pooled = lambda login: f"host=127.0.0.1 port={POOLER_PORT} dbname=pooled user={login}"
        cls.db = Database(pooled("jobsearch_app_login"), auth_dsn=pooled("jobsearch_auth_login"),
                          worker_dsn=direct.replace("user=postgres", "user=jobsearch_worker_login"),
                          maxconn=16, verify_logins=True, profile="neon")
        cls.addClassCleanup(cls.db.close)
        cls.mailer = FakeMailer()
        app = create_app(cls.db, authenticator=SessionAuthenticator(), environment="production",
                         password_registration=True, mailer=cls.mailer, public_url="https://api.example.test")
        cls.app = app

    @classmethod
    def start_pooler(cls):
        d = cls.pg.dir
        (d / "users.txt").write_text("".join(f'"{login}" ""\n' for login in LOGINS))
        (d / "pgbouncer.ini").write_text(f"""[databases]
pooled = host={d} port={PG_PORT} dbname=pooled
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = {POOLER_PORT}
unix_socket_dir =
auth_type = trust
auth_file = {d}/users.txt
pool_mode = transaction
default_pool_size = 2
max_client_conn = 200
ignore_startup_parameters = extra_float_digits
logfile = {d}/pgbouncer.log
pidfile = {d}/pgbouncer.pid
""")
        subprocess.run(["pgbouncer", "-d", str(d / "pgbouncer.ini")], check=True, capture_output=True)
        cls.addClassCleanup(lambda: subprocess.run(["kill", (d / "pgbouncer.pid").read_text().strip()],
                                                   check=False, capture_output=True))
        for _ in range(50):
            try:
                psycopg.connect(f"host=127.0.0.1 port={POOLER_PORT} dbname=pooled user=jobsearch_app_login").close()
                return
            except psycopg.OperationalError:
                time.sleep(0.1)
        raise RuntimeError("pgbouncer did not start")

    def client(self):
        # https so that the Secure production cookies are sent back.
        return TestClient(self.app, base_url="https://testserver", raise_server_exceptions=False)

    def account(self, api):
        email = f"pooled-{uuid.uuid4().hex[:8]}@example.test"
        self.assertEqual(api.post("/api/v1/auth/register", json={
            "email": email, "display_name": "Pooled Person", "password": PASSWORD}).status_code, 202)
        self.assertEqual(api.post("/api/v1/auth/activate", json={"token": self.mailer.last_token()}).status_code, 200)
        signed_in = api.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        org = signed_in.json()["organizations"][0]["organization_id"]
        headers = {"origin": "https://testserver", "x-csrf-token": api.cookies.get("csrf_token"),
                   "x-organization-id": org}
        return email, org, headers, signed_in.json()["user_id"]

    def test_full_flow_through_the_pooler(self):
        api = self.client()
        ready = api.get("/api/v1/ready")
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertEqual(ready.json()["checks"]["schema_version"], migrate.head_version())

        email, org, headers, user = self.account(api)
        self.assertEqual(api.get("/api/v1/me", headers=headers).status_code, 200)
        created = api.post("/api/v1/candidate-profiles", headers=headers,
                           json={"display_name": "Pooled profile", "data": {"headline": "Synthetic"},
                                 "is_synthetic": True})
        self.assertEqual(created.status_code, 201, created.text)
        no_csrf = {k: v for k, v in headers.items() if k != "x-csrf-token"}
        self.assertEqual(api.post("/api/v1/candidate-profiles", headers=no_csrf,
                                  json={"display_name": "x", "data": {}, "is_synthetic": True}).status_code, 403)

        # A job queued in a pooled tenant transaction, processed by the worker on its direct connection.
        grant = SessionGrant(session_hash=session_digest(api.cookies.get("session")), org_id=uuid.UUID(org))
        with self.db.tenant(org, grant) as cur:
            job, created_job = jobs.enqueue(cur, "ingest_posting", payload={
                "raw_text": "Synthetic posting: strategy manager, Dubai. " * 5, "title": "Strategy Manager",
                "company": "Synthetic Co", "location": "Dubai", "url": None, "source_id": None},
                idempotency_key=f"pooled-{uuid.uuid4()}", created_by=uuid.UUID(user))
        self.assertTrue(created_job)
        result = Worker(self.db).run_once()
        self.assertEqual(result["status"], "succeeded", result)
        postings = api.get("/api/v1/job-postings", headers=headers)
        self.assertEqual([p["title"] for p in postings.json()["items"]], ["Strategy Manager"])
        verified = api.get("/api/v1/audit-events/verify", headers=headers)
        self.assertEqual(verified.status_code, 403)  # a candidate is not an organization administrator

        # Another account sees none of it.
        other = self.client()
        _, _, other_headers, _ = self.account(other)
        self.assertEqual(other.get("/api/v1/job-postings", headers=other_headers).json()["items"], [])
        self.assertEqual(other.get("/api/v1/candidate-profiles", headers=other_headers).json()["items"], [])
        crossed = {**other_headers, "x-organization-id": org}
        self.assertEqual(other.get("/api/v1/candidate-profiles", headers=crossed).status_code, 403)

    def test_concurrent_requests_share_two_server_connections(self):
        api = self.client()
        _, _, headers, _ = self.account(api)

        def burst(_):
            client = TestClient(self.app, base_url="https://testserver", raise_server_exceptions=False,
                                cookies=dict(api.cookies))
            return [client.get("/api/v1/dashboard", headers=headers).status_code for _ in range(5)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = [c for batch in pool.map(burst, range(8)) for c in batch]
        self.assertEqual(codes, [200] * 40)

    def test_parameter_values_stay_out_of_pg_stat_activity(self):
        secret = f"SYNTHETIC-SECRET-{uuid.uuid4().hex}"
        api = self.client()
        _, org, headers, _ = self.account(api)
        grant = SessionGrant(session_hash=session_digest(api.cookies.get("session")), org_id=uuid.UUID(org))
        spy = psycopg.connect(self.direct.replace("user=postgres", "user=jobsearch_app_login"), autocommit=True)
        self.addCleanup(spy.close)
        with self.db.tenant(org, grant) as cur:
            cur.execute("SELECT pg_backend_pid() AS pid, %s::text AS echoed", (secret,))
            pid = cur.fetchone()["pid"]
            query = spy.execute("SELECT query FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()[0]
        self.assertIn("$1::text", query)  # track_activities is on: the text is visible, the value is not
        self.assertNotIn(secret, query)


if __name__ == "__main__":
    unittest.main()
