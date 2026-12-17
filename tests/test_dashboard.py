"""Offline tests for the local dashboard (dashboard/), Phase 2 surface.

Phase 3 (jobs, the request queue and its POST routes) is tested in
tests/test_dashboard_phase3.py on the same synthetic workspace.

Every test runs on a synthetic "Acme Corp" workspace in a temporary folder:
no real candidate data, no network beyond 127.0.0.1, no email, no submission.
"""

import hashlib
import http.client
import io
import os
import socket
import sqlite3
import subprocess
import time
import re
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import app_package  # noqa: E402
import approval_store as store  # noqa: E402
import handoff  # noqa: E402
import review_email  # noqa: E402
from dashboard import server as dash_server  # noqa: E402
from dashboard import services, views  # noqa: E402

T0 = datetime(2026, 1, 5, 9, 0, 0, tzinfo=timezone.utc)
PDF = b"%PDF-1.7\n%synthetic\n"
TRACKER = (
    "date,company,sector,role,role_type,channel,status,contact_person,fit_rating,notes,cv_file,cover_letter_file,source,deadline\n"
    "2026-01-02,Acme Corp,Enterprise AI,AI Strategy Manager,,online,applied,,78,synthetic,,,https://careers.acme.example/jobs/1,\n"
    "2026-01-03,Globex,FinTech,Transformation Lead,,online,interview,,70,synthetic,,,https://globex.example/jobs/9,\n"
    "2026-01-04,Initech,Consulting,Strategy Analyst,,online,drafted,,61,synthetic,,,<script>alert(1)</script>,\n"
)
CLAUDE_MD = """# Profile
## Candidate Profile
### Identity
- **Name:** Test Candidate
- **Location:** Testville
- **Contact:** +00 000 000 | secret@example.com
- **Languages:**
  | Language | Level |
  |----------|-------|
  | English | Native |
- **Status:** Exploring
Target levels: Manager, Lead
"""
REVIEW = {
    "location": "Testville", "employment_type": "full_time", "salary": None, "posted_date": "2026-01-01", "deadline": None,
    "verification": {"status": "open", "checked_at": "2026-01-05T08:00:00Z", "method": "employer careers page"},
    "work_authorization": {"country": "Testland", "status": "citizen", "sponsorship_required": False, "posting_says": None},
    "fit": {"score": 78, "verdict": "strong fit", "explanation": "Synthetic.", "strengths": ["a"], "gaps": ["b"], "risks": ["c"]},
}


def _writable(path: Path) -> None:
    for p in path.rglob("*"):
        try:
            os.chmod(p, stat.S_IRWXU)
        except OSError:
            pass


class SyntheticWorkspace(unittest.TestCase):
    def setUp(self):
        import json
        self.root = Path(tempfile.mkdtemp(prefix="dashboard-test-"))
        (self.root / "job_search_tracker.csv").write_text(TRACKER, encoding="utf-8")
        (self.root / "CLAUDE.md").write_text(CLAUDE_MD, encoding="utf-8")
        apps = self.root / "documents" / "applications"
        arch = apps / "globex_transformation_lead"
        arch.mkdir(parents=True)
        (arch / "outcome.md").write_text("# Outcome\n\n## Interview stages reached\n- [x] Phone screen (2026-01-04)\n",
                                         encoding="utf-8")
        inputs = self.root / "inputs"
        inputs.mkdir()
        (inputs / "posting.md").write_text("AI Strategy Manager\n\nLead AI adoption across the business.\n", encoding="utf-8")
        (inputs / "cv.pdf").write_bytes(PDF + b"cv")
        (inputs / "cover.pdf").write_bytes(PDF + b"cover")
        (inputs / "answers.json").write_text(json.dumps({"answers": []}), encoding="utf-8")
        (inputs / "declarations.json").write_text(json.dumps({"declarations": []}), encoding="utf-8")
        (inputs / "review.json").write_text(json.dumps(REVIEW), encoding="utf-8")
        self.db = self.root / "approvals" / "approvals.db"
        conn = store.connect(self.db)
        self.built = app_package.build(company="Acme Corp", role="AI Strategy Manager",
                                       vacancy_url="https://careers.acme.example/jobs/1",
                                       posting=inputs / "posting.md", cv=inputs / "cv.pdf", cover=inputs / "cover.pdf",
                                       answers=inputs / "answers.json", declarations=inputs / "declarations.json",
                                       review=inputs / "review.json", applications_dir=apps, now=T0)
        store.register(conn, Path(self.built["path"]), now=T0)
        self.outbox = self.root / "approvals" / "outbox"
        store.issue(conn, self.built["package_id"], 1, outbox=self.outbox, now=datetime.now(timezone.utc))
        conn.close()
        self.ws = services.Workspace(self.root, self.db)

    def tearDown(self):
        _writable(self.root)
        shutil.rmtree(self.root, ignore_errors=True)


class ServiceTests(SyntheticWorkspace):
    def test_pipeline_comes_from_report_data(self):
        p = self.ws.pipeline()
        self.assertEqual(p["counts"]["Active"], 1)
        self.assertEqual(p["counts"]["Interview"], 1)
        self.assertEqual(p["counts"]["Drafted"], 1)
        self.assertEqual(dict(p["funnel"])["Applied"], 2)

    def test_missing_tracker_is_a_message_not_an_exit(self):
        (self.root / "job_search_tracker.csv").unlink()
        self.assertIn("error", self.ws.pipeline())

    def test_package_detail_and_live_integrity(self):
        pkg = self.ws.package(self.built["package_id"], 1)
        self.assertEqual(pkg["status"], "pending_approval")
        self.assertTrue(pkg["integrity"]["ok"])
        self.assertIn("approval_store.py approve", pkg["approve_command"])
        cv = Path(self.built["path"]) / "cv.pdf"
        os.chmod(cv, stat.S_IRUSR | stat.S_IWUSR)
        cv.write_bytes(PDF + b"edited")
        self.assertFalse(self.ws.package(self.built["package_id"], 1)["integrity"]["ok"])

    def test_package_ids_are_validated(self):
        self.assertIsNone(self.ws.package("../../etc", 1))
        self.assertIsNone(self.ws.package("pkg_0000000000000000", 1))

    def test_reading_never_changes_the_database(self):
        before = self.db.read_bytes()
        for _ in range(2):
            self.ws.packages(), self.ws.package(self.built["package_id"], 1), self.ws.audit(), self.ws.pipeline()
        self.assertEqual(before, self.db.read_bytes())

    def test_database_connection_is_read_only(self):
        conn = self.ws._connect()
        try:
            import sqlite3
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM audit")
        finally:
            conn.close()

    def test_audit_chain_and_no_event_details(self):
        a = self.ws.audit()
        self.assertTrue(a["chain"]["ok"])
        self.assertTrue(all(set(ev) == {"seq", "at", "event", "package_id", "version"} for ev in a["events"]))

    def test_profile_omits_contact_details(self):
        prof = self.ws.profile()
        self.assertEqual(prof["fields"]["Name"], "Test Candidate")
        self.assertNotIn("Contact", prof["fields"])
        self.assertEqual(prof["languages"], [("English", "Native")])
        self.assertNotIn("secret@example.com", views.profile(prof))


class ViewTests(SyntheticWorkspace):
    def test_third_party_text_is_escaped_and_not_linked(self):
        pipe = self.ws.pipeline()
        self.assertNotIn("<script>alert(1)</script>", views.pipeline(pipe))
        [hostile] = [r for r in pipe["rows"] if r["company"] == "Initech"]  # its posting link is a script tag
        html = views.application_detail(hostile)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_pages_emit_no_scripts_or_forms(self):
        pages = [views.overview(self.ws.pipeline(), self.ws.packages(), self.ws.audit(), self.ws.profile()),
                 views.pipeline(self.ws.pipeline()), views.packages(self.ws.packages()),
                 views.package_detail(self.ws.package(self.built["package_id"], 1)),
                 views.audit(self.ws.audit()), views.profile(self.ws.profile())]
        for html in pages:
            self.assertNotRegex(html, r"<script|<form|<iframe")


class ServerTests(SyntheticWorkspace):
    def setUp(self):
        super().setUp()
        self.server, self.token = dash_server.create_server(self.ws, port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def request(self, method, path, host=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        return resp, body

    def session(self):
        resp, _ = self.request("GET", f"/?t={self.token}")
        self.assertEqual(resp.status, 303)
        cookie = resp.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return cookie.split(";")[0]

    def test_binds_to_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        source = (REPO / "dashboard" / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("0.0.0.0", source)
        self.assertNotRegex(source, r"add_argument\(\s*['\"]--host")

    def test_requires_the_session_token(self):
        self.assertEqual(self.request("GET", "/")[0].status, 403)
        self.assertEqual(self.request("GET", "/?t=wrong")[0].status, 403)
        self.assertEqual(self.request("GET", "/", cookie="jobos_session=wrong")[0].status, 403)
        cookie = self.session()
        for path in ("/", "/pipeline", "/packages", "/audit", "/profile", f"/packages/{self.built['package_id']}/1"):
            resp, body = self.request("GET", path, cookie=cookie)
            self.assertEqual(resp.status, 200, path)
            self.assertIn("default-src 'none'", resp.getheader("Content-Security-Policy"))
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_rejects_foreign_host_headers(self):
        cookie = self.session()
        resp, _ = self.request("GET", "/", host="evil.example", cookie=cookie)
        self.assertEqual(resp.status, 421)

    def test_is_read_only(self):
        cookie = self.session()
        for method in ("PUT", "PATCH", "DELETE"):
            self.assertEqual(self.request(method, "/packages", cookie=cookie)[0].status, 405)
        # POST exists only for the request queue, and only with our Origin and the CSRF token.
        self.assertEqual(self.request("POST", "/packages", cookie=cookie)[0].status, 403)

    def test_no_file_or_code_is_reachable(self):
        cookie = self.session()
        for path in ("/approvals/outbox", "/static/../approvals/approvals.db", "/documents/applications",
                     "/packages/../../etc/passwd", "/job_search_tracker.csv"):
            self.assertEqual(self.request("GET", path, cookie=cookie)[0].status, 404, path)
        code_file = next(self.outbox.glob("*.code"))
        code = code_file.read_text(encoding="ascii").strip()
        for path in ("/", "/packages", f"/packages/{self.built['package_id']}/1", "/audit"):
            self.assertNotIn(code, self.request("GET", path, cookie=cookie)[1])


class IntegrityVariantTests(SyntheticWorkspace):
    """Live re-verification catches every kind of tampering, and never reads outside documents/applications."""

    def setUp(self):
        super().setUp()
        self.pkgdir = Path(self.built["path"])
        os.chmod(self.pkgdir, stat.S_IRWXU)
        for f in self.pkgdir.iterdir():
            os.chmod(f, stat.S_IRUSR | stat.S_IWUSR)

    def integrity(self):
        return self.ws.package(self.built["package_id"], 1)["integrity"]

    def set_path(self, value):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE packages SET path=?", (str(value),))
        conn.commit()
        conn.close()

    def test_extra_file_is_detected(self):
        (self.pkgdir / "extra.txt").write_text("x", encoding="utf-8")
        self.assertFalse(self.integrity()["ok"])
        (self.pkgdir / "extra.txt").unlink()
        self.assertTrue(self.integrity()["ok"])

    def test_edited_manifest_is_detected(self):
        manifest = self.pkgdir / "manifest.json"
        manifest.write_bytes(manifest.read_bytes().replace(b"{", b"{ ", 1))
        self.assertFalse(self.integrity()["ok"])

    def test_missing_file_is_detected(self):
        (self.pkgdir / "answers.json").unlink()
        self.assertFalse(self.integrity()["ok"])

    def test_paths_outside_applications_are_never_read(self):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.root / "documents" / "applications" / "linked"
        link.symlink_to(outside, target_is_directory=True)
        for target in (link, "/etc", self.root, self.root / "documents" / "applications" / ".." / ".."):
            self.set_path(target)
            with mock.patch.object(services.app_package, "verify", side_effect=AssertionError("read outside")):
                result = self.integrity()
            self.assertFalse(result["ok"], target)
            self.assertIn("outside documents/applications", result["reason"])

    def test_missing_folder_is_reported(self):
        self.set_path(self.root / "documents" / "applications" / "gone")
        self.assertEqual(self.integrity()["reason"], "package folder is missing")

    def test_database_path_with_uri_characters(self):
        # "?" cannot appear in a Windows file name; "#", "%" and spaces can, and break a URI the same way.
        odd = self.root / ("dir #frag %41" + (" ?x=1" if os.name != "nt" else ""))
        odd.mkdir()
        shutil.copy(self.db, odd / "approvals.db")
        ws = services.Workspace(self.root, odd / "approvals.db")
        self.assertEqual(len(ws.packages()), 1)
        self.assertFalse((self.root / "dir ").exists())


class HardenedServerTests(ServerTests):
    """Behavioural attacks over raw sockets against the running server."""

    def setUp(self):
        SyntheticWorkspace.setUp(self)
        self.server, self.token = dash_server.create_server(self.ws, port=0, timeout=2)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.stderr = io.StringIO()
        patcher = mock.patch("sys.stderr", self.stderr)
        patcher.start()
        self.addCleanup(patcher.stop)

    def raw(self, data: bytes) -> bytes:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        out = b""
        try:
            sock.sendall(data)
            while chunk := sock.recv(65536):
                out += chunk
        except OSError:
            pass
        finally:
            sock.close()
        return out

    def get(self, path, headers=b"", cookie=None, method=b"GET", host=None):
        host = host if host is not None else b"Host: 127.0.0.1:%d\r\n" % self.port
        cookie_line = f"Cookie: {cookie}\r\n".encode() if cookie else b""
        return self.raw(method + b" " + path.encode() + b" HTTP/1.0\r\n" + host + cookie_line + headers + b"\r\n")

    @staticmethod
    def status(resp: bytes) -> int:
        line = resp.split(b"\r\n", 1)[0].split()
        return int(line[1]) if len(line) > 1 and line[1].isdigit() else 0

    def assert_secure(self, resp: bytes):
        self.assertIn(b"Content-Security-Policy: default-src 'none'", resp)
        self.assertIn(b"X-Content-Type-Options: nosniff", resp)
        self.assertIn(b"Cache-Control: no-store", resp)

    def fingerprint(self):
        return {str(p.relative_to(self.root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def tearDown(self):
        super().tearDown()
        self.assertNotIn("Traceback", self.stderr.getvalue())

    # -------------------------------------------------- tokens and sessions
    def test_login_link_works_once(self):
        cookie = self.session()
        self.assertEqual(self.status(self.get(f"/?t={self.token}")), 403)
        resp = self.get(f"/?t={self.token}", cookie=cookie)
        self.assertEqual(self.status(resp), 303)
        self.assertIn(b"Location: /\r\n", resp)

    def test_session_cookie_is_separate_and_expires(self):
        resp = self.request("GET", f"/?t={self.token}")[0]
        set_cookie = resp.getheader("Set-Cookie")
        self.assertNotIn(self.token, set_cookie)
        self.assertIn("Max-Age=28800", set_cookie)
        self.assertEqual(resp.getheader("Location"), "/")
        cookie = set_cookie.split(";")[0]
        self.assertEqual(self.status(self.get("/", cookie=cookie)), 200)
        self.assertEqual(self.status(self.get("/", cookie=f"jobos_session={self.token}")), 403)
        with self.server.auth.lock:
            for key, (_, csrf) in self.server.auth.sessions.items():
                self.server.auth.sessions[key] = (time.time() - 1, csrf)
        self.assertEqual(self.status(self.get("/", cookie=cookie)), 403)
        self.assertEqual(self.server.auth.sessions, {})

    def test_redirect_never_follows_the_request_path(self):
        resp = self.get(f"//evil.example/x?t={self.token}")
        self.assertIn(b"Location: /\r\n", resp)

    def test_invalid_tokens_and_cookies_are_refused_cleanly(self):
        self.assertEqual(self.status(self.raw("GET /?t=é HTTP/1.0\r\n".encode() + b"Host: 127.0.0.1:%d\r\n\r\n" % self.port)), 403)
        self.assertEqual(self.status(self.get("/?t=")), 403)
        self.assertEqual(self.status(self.get("/", cookie="jobos_session=é")), 403)
        self.assertEqual(self.status(self.get("/", headers=b'Cookie: jobos_session="x; \x01=\r\n')), 403)
        near_miss = self.token[:-1] + ("B" if self.token.endswith("A") else "A")  # never equal to the real token
        self.assertEqual(self.status(self.get("/?t=" + near_miss)), 403)
        self.assertEqual(self.status(self.get("/", cookie=self.session())), 200)  # a near-miss did not burn the link

    # -------------------------------------------------- host and origin
    def test_host_validation(self):
        cookie = self.session()
        for host in (b"", b"Host: 127.0.0.1.:%d\r\n" % self.port, b"Host: localhost.evil:%d\r\n" % self.port,
                     b"Host: 127.0.0.1:1\r\n", b"Host: [::1]:%d\r\n" % self.port, b"Host: evil.example\r\n"):
            resp = self.get("/", cookie=cookie, host=host)
            self.assertEqual(self.status(resp), 421, host)
            self.assert_secure(resp)
        self.assertEqual(self.status(self.get("/", cookie=cookie, host=b"Host: localhost:%d\r\n" % self.port)), 200)

    def test_origin_validation(self):
        cookie = self.session()
        for headers in (b"Origin: https://evil.example\r\n", b"Origin: null\r\n", b"Origin: http://127.0.0.1:1\r\n",
                        b"Origin: http://127.0.0.1:%d.evil\r\n" % self.port,
                        b"Sec-Fetch-Site: cross-site\r\n", b"Sec-Fetch-Site: same-site\r\n"):
            self.assertEqual(self.status(self.get("/", headers=headers, cookie=cookie)), 403, headers)
        for headers in (b"Origin: http://127.0.0.1:%d\r\nSec-Fetch-Site: same-origin\r\n" % self.port,
                        b"Sec-Fetch-Site: none\r\n"):
            self.assertEqual(self.status(self.get("/", headers=headers, cookie=cookie)), 200, headers)

    # -------------------------------------------------- methods, paths, malformed input
    def test_every_other_method_is_refused_with_headers(self):
        cookie = self.session()
        for method in (b"PUT", b"PATCH", b"DELETE", b"OPTIONS", b"TRACE", b"CONNECT"):
            resp = self.get("/", cookie=cookie, method=method)
            self.assertEqual(self.status(resp), 405, method)
            self.assert_secure(resp)
        resp = self.get("/", cookie=cookie, method=b"POST")  # no Origin: refused before anything is read
        self.assertEqual(self.status(resp), 403)
        self.assert_secure(resp)
        resp = self.get("/", cookie=cookie, method=b"PROPFIND")
        self.assertEqual(self.status(resp), 501)
        self.assert_secure(resp)
        resp = self.get("/", cookie=cookie, method=b"HEAD")
        self.assertEqual(self.status(resp), 200)
        self.assertEqual(resp.split(b"\r\n\r\n", 1)[1], b"")

    def test_path_traversal_and_private_files(self):
        cookie = self.session()
        pid = self.built["package_id"]
        for path in ("/%2e%2e/approvals/approvals.db", "/static/..%2fCLAUDE.md", "/static/../CLAUDE.md", "/\\..\\CLAUDE.md",
                     "//etc/passwd", f"/packages/{pid}/1/extra", f"/packages/{pid}/0", f"/packages/{pid}/-1",
                     "/packages/pkg_ZZZ/1", "/approvals/outbox", "/job_search_tracker.csv", "/documents/applications",
                     "/CLAUDE.md", "/job_scraper/seen_jobs.json", "/static/app.css/../../CLAUDE.md"):
            resp = self.get(path, cookie=cookie)
            self.assertIn(self.status(resp), (400, 404), path)
            self.assert_secure(resp)
        self.assertEqual(self.status(self.get("/packages?x=1", cookie=cookie)), 200)

    def test_malformed_requests_get_clean_errors(self):
        cookie = self.session()
        resp = self.raw(b"GARBAGE\r\n\r\n")
        self.assertEqual(self.status(resp), 400)
        self.assert_secure(resp)
        resp = self.raw(b"POST /\r\n\r\n")  # HTTP/0.9 with a non-GET method
        self.assertEqual(self.status(resp), 400)
        self.assert_secure(resp)
        resp = self.raw(b"GET /\r\n\r\n")  # a genuine HTTP/0.9 request has no Host, so it is refused, with headers
        self.assertEqual(self.status(resp), 421)
        self.assert_secure(resp)
        self.assertEqual(self.status(self.get("/" + "a" * 70000, cookie=cookie)), 414)
        self.assertEqual(self.status(self.get("/", headers=b"X: " + b"a" * 70000 + b"\r\n", cookie=cookie)), 431)
        many = b"".join(b"X%d: a\r\n" % i for i in range(101))
        self.assertEqual(self.status(self.get("/", headers=many, cookie=cookie)), 431)

    def test_slow_client_is_disconnected(self):
        start = time.monotonic()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            sock.sendall(b"GET / HTTP/1.1\r\n")
            try:
                sock.recv(10)
            except OSError:
                pass
        finally:
            sock.close()
        self.assertLess(time.monotonic() - start, 6)

    # -------------------------------------------------- hostile content
    def test_hostile_values_are_escaped_and_never_linked(self):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE packages SET company=?, role=?, vacancy_url=?",
                     ('Acme"><img src=x onerror=alert(1)>', "<b>Role</b>", "javascript:alert(1)"))
        conn.commit()
        conn.close()
        claude = self.root / "CLAUDE.md"
        claude.write_text(claude.read_text(encoding="utf-8").replace("Test Candidate", "<script>x</script>"),
                          encoding="utf-8")
        cookie = self.session()
        pid = self.built["package_id"]
        for path in ("/", "/pipeline", "/packages", f"/packages/{pid}/1", "/audit", "/profile"):
            body = self.get(path, cookie=cookie).split(b"\r\n\r\n", 1)[1].decode("utf-8")
            for raw in ("<img src=x", "<script>", "<b>Role</b>", 'href="javascript:', "secret@example.com",
                        "+00 000 000", "Exploring"):
                self.assertNotIn(raw, body, (path, raw))
            self.assertNotRegex(body, r"<script|<form|<iframe")

    # -------------------------------------------------- immutability and forbidden actions
    def test_traffic_changes_nothing_and_reaches_no_forbidden_action(self):
        calls = []

        def trap(name):
            def hit(*args, **kwargs):
                calls.append(name)
                raise AssertionError(f"forbidden call: {name}")
            return hit

        targets = [(store, n) for n in ("approve", "issue", "reject", "register", "connect", "status", "audit",
                                        "sweep_expired", "backup", "restore") if hasattr(store, n)]
        targets += [(app_package, "build")]
        targets += [(review_email, n) for n in ("prepare_draft", "record_draft", "render") if hasattr(review_email, n)]
        targets += [(handoff, n) for n in ("check", "attest_open", "record_submitted", "record_failed") if hasattr(handoff, n)]
        targets += [(subprocess, "Popen"), (os, "system")]
        real_connect = socket.socket.connect

        def loopback_only(sock, address):
            if not (isinstance(address, tuple) and address[0] == "127.0.0.1"):
                calls.append(f"connect {address!r}")
                raise AssertionError("outbound connection")
            return real_connect(sock, address)

        before = self.fingerprint()
        patches = [mock.patch.object(mod, name, trap(name)) for mod, name in targets]
        patches.append(mock.patch.object(socket.socket, "connect", loopback_only))
        for p in patches:
            p.start()
        try:
            cookie = self.session()
            pid = self.built["package_id"]
            for path in ("/", "/pipeline", "/packages", f"/packages/{pid}/1", "/audit", "/profile", "/static/app.css",
                         "/missing", "/approvals/outbox", f"/?t={self.token}"):
                for method in (b"GET", b"HEAD", b"POST", b"DELETE"):
                    self.get(path, cookie=cookie, method=method)
            self.raw(b"GARBAGE\r\n\r\n")
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(calls, [])
        self.assertEqual(before, self.fingerprint())


class BoundaryTests(unittest.TestCase):
    """The dashboard package must never gain the power to approve, issue codes, draft, send or submit."""

    FORBIDDEN = [r"\bapprove\s*\(", r"\.issue\s*\(", r"prepare_draft", r"record_draft", r"record_submitted",
                 r"record_failed", r"attest_open", r"\bsmtplib\b", r"urllib\.request", r"\bimport\s+requests\b", r"\bfrom\s+requests\b",
                 r"\bsocket\.create_connection", r"\bimport\s+handoff\b", r"\bhandoff\.", r"\breview_email\b", r"outbox", r"\.connect\(\s*self\.db",
                 r"approval_store\.connect", r"approval_store\.status", r"\.write_text\(", r"\.write_bytes\(", r"open\([^)]*['\"]w"]

    def test_dashboard_source_has_no_write_or_send_capability(self):
        for path in sorted((REPO / "dashboard").glob("*.py")):
            source = path.read_text(encoding="utf-8")
            code = re.sub(r'""".*?"""', "", source, flags=re.S)
            code = "\n".join(line.split("#", 1)[0] for line in code.splitlines())
            for pattern in self.FORBIDDEN:
                self.assertIsNone(re.search(pattern, code), f"{path.name}: forbidden pattern {pattern}")


if __name__ == "__main__":
    unittest.main()
