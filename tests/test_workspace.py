"""Candidate workspace pages (dashboard/workspace.py) against the real API and PostgreSQL."""
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import psycopg2
    from starlette.testclient import TestClient
    from backend.api.app import create_app
    from backend.api.auth import SessionAuthenticator
    from backend.app.db import Database
    from backend.db import ephemeral, migrate
    from dashboard import workspace
    DEPS = ephemeral.available()
except ImportError:
    DEPS = False

if not DEPS and os.environ.get("BACKEND_PLATFORM_TESTS_REQUIRED") == "1":
    raise RuntimeError("workspace tests require the backend dependencies and PostgreSQL binaries")

HOST = "http://127.0.0.1"
GOAL = "/?goal=AI+roles+in+Dubai.+Exclude+sales+and+night+shifts"


@unittest.skipUnless(DEPS, "requires the backend dependencies and PostgreSQL binaries")
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg = ephemeral.EphemeralPostgres().start()
        cls.addClassCleanup(pg.stop)
        dsn = pg.create_database("workspace")
        conn = psycopg2.connect(dsn)
        migrate.migrate(conn)
        conn.close()
        role = lambda name: dsn.replace("user=postgres", f"user=jobsearch_{name}_login")
        db = Database(role("app"), auth_dsn=role("auth"), worker_dsn=role("worker"), verify_logins=True)
        cls.addClassCleanup(db.close)
        cls.app = staticmethod(workspace.create_workspace(
            create_app(db, authenticator=SessionAuthenticator(), environment="test")))
        cls.accounts = {name: (email, password) for name, email, password in workspace.seed(db, dsn)}

    def browser(self, name=None):
        b = TestClient(self.app, base_url=HOST, follow_redirects=False)
        if name:
            email, password = self.accounts[name]
            r = b.post("/login", data={"email": email, "password": password}, headers={"origin": HOST})
            self.assertEqual((r.status_code, r.headers["location"]), (303, "/"), r.text)
        return b

    def csrf(self, b):
        return re.search(r'name="csrf" value="([^"]+)"', b.get("/decisions").text)[1]

    def decide(self, b, job, decision, csrf=None, origin=HOST):
        return b.post("/decide", headers={"origin": origin}, data={
            "job": job, "decision": decision, "csrf": csrf or self.csrf(b)})

    def test_journey(self):
        b = self.browser("candidate")
        self.assertIn("AI strategy", b.get("/profile").text)
        page = b.get(GOAL).text
        self.assertLess(page.index("AI Transformation Manager"), page.index("Machine Learning Engineer"))
        self.assertIn("Could not check: night shifts", page)
        self.assertIn("Sales Development Representative, AI", page.split("Excluded jobs")[1])
        self.assertIn('You excluded "sales": mainly sales: 3 of 4 responsibilities', page)
        self.assertNotIn("Sales Development", page.split("Excluded jobs")[0])
        self.assertIn("Score breakdown", b.get("/job/j01").text)
        for job, decision in (("j01", "approved"), ("j05", "declined")):
            self.assertEqual(self.decide(b, job, decision).headers["location"], "/decisions?saved=1")
        history = self.browser("candidate").get("/decisions").text  # a new session: the decision is stored
        self.assertIn("AI Transformation Manager", history)
        self.assertIn("Simulated, not sent", history)
        self.assertEqual(self.decide(b, "j10", "approved").status_code, 409)  # weak match
        # Another candidate sees nothing; only the organization's administrator sees the audit log.
        self.assertIn("No decisions yet", self.browser("other").get("/decisions").text)
        self.assertEqual(b.get("/audit").status_code, 403)
        audit = self.browser("admin").get("/audit")
        self.assertEqual(audit.status_code, 200)
        self.assertIn("chain intact", audit.text)
        self.assertIn("agent.decision_approved", audit.text)

    def test_each_account_is_scored_on_its_own_saved_profile(self):
        top = lambda b: re.search(r"<h3>1\. <a[^>]*>([^<]+)", b.get("/?run=1").text)[1]
        b = self.browser("other")
        self.assertEqual(top(b), "Machine Learning Engineer")
        self.assertIn("Demo Engineer", b.get("/?run=1").text)
        self.assertNotIn("Demo Strategist", b.get("/profile").text)
        self.assertEqual(top(self.browser("candidate")), "AI Transformation Manager")
        # No profile of their own: told to save one, not scored on a colleague's.
        admin = self.browser("admin")
        page = admin.get("/?run=1")
        self.assertEqual(page.status_code, 409)
        self.assertIn('href="/profile"', page.text)
        sent = {"display_name": "Synthetic admin", "headline": "", "years": "5", "locations": "", "employment_types": "",
                "skills": "Product discovery, Agentic AI\nLLM applications, Go-to-market"}
        save = lambda csrf, **change: admin.post("/profile", headers={"origin": HOST}, data={**sent, "csrf": csrf, **change})
        self.assertEqual(save("forged").status_code, 403)
        self.assertEqual(save(self.csrf(admin), years="many").status_code, 422)
        self.assertEqual(save(self.csrf(admin)).status_code, 303)
        self.assertEqual(top(admin), "Senior Product Manager, Agentic AI")
        self.assertEqual(save(self.csrf(admin), skills="SQL, Tableau, Payments analytics").status_code, 303)
        self.assertEqual(top(admin), "Data Analyst, Payments")
        self.assertIn("Synthetic admin", admin.get("/profile").text)

    def test_signed_out_and_forged_requests_are_refused(self):
        anonymous = self.browser()
        for path in ("/", "/job/j01", "/decisions", "/profile", "/audit"):
            r = anonymous.get(path)
            self.assertEqual((r.status_code, r.headers["location"]), (303, "/login"), path)
        bad = anonymous.post("/login", data={"email": "candidate@example.test", "password": "wrong"}, headers={"origin": HOST})
        self.assertEqual(bad.status_code, 401)
        self.assertNotIn("set-cookie", bad.headers)
        b = self.browser("other")
        self.assertEqual(self.decide(b, "j01", "approved", csrf="forged").status_code, 403)
        self.assertEqual(self.decide(b, "j01", "approved", origin="https://evil.test").status_code, 403)
        self.assertIn("No decisions yet", b.get("/decisions").text)
        self.assertEqual(b.get("/login", headers={"host": "evil.test"}).status_code, 400)
        token, cookies = self.csrf(b), dict(b.cookies)
        self.assertEqual(b.post("/logout", data={"csrf": token}, headers={"origin": HOST}).headers["location"], "/login")
        replay = TestClient(self.app, base_url=HOST, follow_redirects=False, cookies=cookies)
        self.assertEqual(replay.get("/decisions").headers["location"], "/login")  # revoked, not just forgotten

    def test_input_is_escaped_and_headers_are_strict(self):
        r = self.browser("candidate").get("/?goal=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script", r.text)
        self.assertIn("default-src 'none'", r.headers["content-security-policy"])
        self.assertEqual(r.headers["x-frame-options"], "DENY")


if __name__ == "__main__":
    unittest.main()
