"""Offline tests for dashboard Phase 3: jobs, the profile summary and the request queue.

Same synthetic "Acme Corp" workspace as tests/test_dashboard.py, plus a synthetic
seen_jobs.json. No real candidate data, no network beyond 127.0.0.1. The POST
routes may write only under requests/, and only through tools/request_queue.
"""

import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import unittest
from datetime import date, timedelta
from html import escape
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlencode

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import app_package  # noqa: E402
import approval_store as store  # noqa: E402
import handoff  # noqa: E402
import request_queue  # noqa: E402
import review_email  # noqa: E402
from dashboard import server as dash_server  # noqa: E402
from dashboard import views  # noqa: E402
from dashboard import views  # noqa: E402
from tests.test_dashboard import SyntheticWorkspace  # noqa: E402

TODAY = date.today()
KEY = "acme-corp_head-of-ai-transformation"
HOSTILE_KEY = "evil-co_x"


def seen_jobs():
    return {"seen": {
        KEY: {"title": "Head of AI Transformation", "company": "Acme Corp", "url": "https://careers.acme.example/jobs/7",
              "location": "Dubai", "status": "ranked", "rank_score": 81, "rank_verdict": "Strong Fit",
              "location_verdict": "PASS", "language_gate": "PASS", "guard": "clean",
              "deadline": (TODAY + timedelta(days=3)).isoformat(), "strengths": ["Enterprise AI strategy"],
              "gaps": ["No direct banking role"]},
        "globex_ops-lead": {"title": "Ops Lead", "company": "Globex", "url": "https://globex.example/j/3",
                            "status": "ranked", "rank_score": 70, "rank_verdict": "Good Fit",
                            "location_verdict": "FAIL", "language_gate": "PASS",
                            "posted_date": (TODAY - timedelta(days=90)).isoformat()},
        "legacy_verdict": {"title": "Legacy", "company": "Umbrella", "url": "https://umbrella.example/j",
                           "status": "ranked", "rank_score": 50, "location": "FLAG", "language_gate": "FLAG",
                           "language_note": "fluent Arabic"},
        "initech_new-role": {"title": "Strategy Lead", "company": "Initech", "url": "https://initech.example/j/1",
                             "status": "new", "fit": "high"},
        "old_expired": {"title": "Gone", "company": "Old", "url": "https://old.example", "status": "expired"},
        HOSTILE_KEY: {"title": '<img src=x onerror=alert(1)>Role', "company": "<b>Evil</b>",
                      "url": "javascript:alert(1)", "status": "ranked", "rank_score": 90,
                      "rank_verdict": "Strong Fit", "location_verdict": "PASS", "language_gate": "PASS",
                      "guard": "posting_guard: ⚠ 2 hidden blocks", "strengths": ["<script>alert(1)</script>"],
                      "gaps": ['<a href="https://evil.example">click</a>']},
    }}


class Phase3Workspace(SyntheticWorkspace):
    def setUp(self):
        super().setUp()
        (self.root / "job_scraper").mkdir()
        (self.root / "job_scraper" / "seen_jobs.json").write_text(json.dumps(seen_jobs()), encoding="utf-8")


class JobServiceTests(Phase3Workspace):
    def test_groups_follow_rank_rules(self):
        groups = self.ws.jobs()["groups"]
        self.assertEqual([j["key"] for j in groups["shortlist"]], [HOSTILE_KEY, KEY, "legacy_verdict"])
        self.assertEqual([j["key"] for j in groups["vetoed"]], ["globex_ops-lead"])
        self.assertEqual([j["key"] for j in groups["new"]], ["initech_new-role"])
        self.assertEqual([j["key"] for j in groups["expired"]], ["old_expired"])

    def test_flags(self):
        jobs = {j["key"]: j for g in self.ws.jobs()["groups"].values() for j in g}
        self.assertIn(("warn", "closes in 3 days"), jobs[KEY]["flags"])
        self.assertIn(("info", "earlier application: applied"), jobs[KEY]["flags"])  # tracker has Acme Corp
        self.assertIn(("bad", "location FAIL"), jobs["globex_ops-lead"]["flags"])
        self.assertTrue(any(t.startswith("posted ") for _, t in jobs["globex_ops-lead"]["flags"]))
        legacy = jobs["legacy_verdict"]
        self.assertEqual(legacy["location_verdict"], "FLAG")  # rank_state's legacy fallback
        self.assertIsNone(legacy["place"])  # a verdict is never shown as a place
        self.assertIn(("warn", "posting guard flagged"), jobs[HOSTILE_KEY]["flags"])

    def test_missing_or_broken_job_list_is_a_message(self):
        path = self.root / "job_scraper" / "seen_jobs.json"
        path.write_text("{broken", encoding="utf-8")
        self.assertIn("error", self.ws.jobs())
        path.unlink()
        self.assertIn("error", self.ws.jobs())
        self.assertIsNone(self.ws.job(KEY))

    def test_job_lookup_is_exact(self):
        self.assertEqual(self.ws.job(KEY)["title"], "Head of AI Transformation")
        for bad in ("", "x" * 201, "../seen_jobs.json", KEY.upper(), None):
            self.assertIsNone(self.ws.job(bad))

    def test_profile_reads_sectors_and_deal_breakers_but_no_contact(self):
        claude = self.root / "CLAUDE.md"
        claude.write_text(claude.read_text(encoding="utf-8") + "\n### Target Sectors\n- **AI:** Acme\n- Banks\n"
                          "\n### Deal-breakers\n- Pure sales\n", encoding="utf-8")
        prof = self.ws.profile()
        self.assertEqual(prof["sectors"], ["AI: Acme", "Banks"])
        self.assertEqual(prof["deal_breakers"], ["Pure sales"])
        html = views.profile(prof)
        self.assertNotIn("secret@example.com", html)
        self.assertNotIn("+00 000 000", html)


class Phase3Server(Phase3Workspace):
    def setUp(self):
        super().setUp()
        self.server, self.token = dash_server.create_server(self.ws, port=0, timeout=2)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.stderr = io.StringIO()
        patcher = mock.patch("sys.stderr", self.stderr)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()
        self.assertNotIn("Traceback", self.stderr.getvalue())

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

    def get(self, path, cookie=None, headers=b""):
        cookie_line = f"Cookie: {cookie}\r\n".encode() if cookie else b""
        return self.raw(b"GET " + path.encode() + b" HTTP/1.0\r\nHost: 127.0.0.1:%d\r\n" % self.port
                        + cookie_line + headers + b"\r\n")

    def post(self, path, fields=None, cookie=None, origin="own", body=None, ctype="application/x-www-form-urlencoded",
             extra=b"", host=None):
        body = body if body is not None else urlencode(fields or {}).encode()
        head = f"POST {path} HTTP/1.0\r\nHost: {host or f'127.0.0.1:{self.port}'}\r\n"
        if origin == "own":
            head += f"Origin: {self.origin}\r\n"
        elif origin is not None:
            head += f"Origin: {origin}\r\n"
        if cookie:
            head += f"Cookie: {cookie}\r\n"
        if ctype:
            head += f"Content-Type: {ctype}\r\n"
        head += f"Content-Length: {len(body)}\r\n"
        return self.raw(head.encode() + extra + b"\r\n" + body)

    @staticmethod
    def status(resp: bytes) -> int:
        line = resp.split(b"\r\n", 1)[0].split()
        return int(line[1]) if len(line) > 1 and line[1].isdigit() else 0

    @staticmethod
    def body(resp: bytes) -> str:
        return resp.split(b"\r\n\r\n", 1)[1].decode("utf-8")

    def session(self):
        resp = self.get(f"/?t={self.token}")
        self.assertEqual(self.status(resp), 303)
        return re.search(rb"Set-Cookie: (jobos_session=[^;]+)", resp).group(1).decode()

    def csrf(self, cookie, path="/jobs"):
        return re.search(r'name="csrf" value="([^"]+)"', self.body(self.get(path, cookie=cookie))).group(1)

    def queued(self):
        return request_queue.list_requests(self.root)["requests"]


class Phase3ServerTests(Phase3Server):
    def test_pages_render_with_security_headers(self):
        cookie = self.session()
        for path in ("/", "/jobs", f"/jobs/{quote(KEY, safe='')}", "/requests", "/profile"):
            resp = self.get(path, cookie=cookie)
            self.assertEqual(self.status(resp), 200, path)
            self.assertIn(b"form-action 'self'", resp)
            self.assertIn(b"Referrer-Policy: same-origin", resp)
            self.assertNotIn("<script", self.body(resp))

    def test_unknown_or_malformed_job_paths_are_404(self):
        cookie = self.session()
        for path in ("/jobs/missing_key", "/jobs/%ff%fe", "/jobs/a/b", "/jobs/" + "x" * 700, "/requests/req_123",
                     "/requests/req_0000000000000000"):
            self.assertEqual(self.status(self.get(path, cookie=cookie)), 404, path)

    def test_hostile_job_values_are_escaped_and_never_linked(self):
        cookie = self.session()
        for path in ("/jobs", f"/jobs/{quote(HOSTILE_KEY, safe='')}"):
            body = self.body(self.get(path, cookie=cookie))
            for raw in ("<img src=x", "<b>Evil</b>", "<script>", 'href="javascript:', 'href="https://evil.example"'):
                self.assertNotIn(raw, body, (path, raw))

    def test_queue_evaluate_then_view_then_cancel(self):
        cookie = self.session()
        token = self.csrf(cookie)
        resp = self.post("/requests/new", {"csrf": token, "kind": "evaluate", "job": KEY}, cookie=cookie)
        self.assertEqual(self.status(resp), 303, resp)
        rid = re.search(rb"Location: /requests/(req_[0-9a-f]{16})\r\n", resp).group(1).decode()
        [doc] = self.queued()
        self.assertEqual((doc["id"], doc["kind"], doc["status"]), (rid, "evaluate", "queued"))
        self.assertEqual(doc["job"]["url"], "https://careers.acme.example/jobs/7")
        page = self.body(self.get(f"/requests/{rid}", cookie=cookie))
        self.assertIn("Head of AI Transformation", page)
        self.assertIn("/process-requests", page)
        # duplicate: refused with a message, nothing new written
        dup = self.post("/requests/new", {"csrf": token, "kind": "evaluate", "job": KEY}, cookie=cookie)
        self.assertEqual(self.status(dup), 409)
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.status(self.post(f"/requests/{rid}/cancel", {"csrf": token}, cookie=cookie)), 303)
        self.assertEqual(self.queued()[0]["status"], "cancelled")
        self.assertEqual(self.status(self.post(f"/requests/{rid}/cancel", {"csrf": token}, cookie=cookie)), 409)

    def test_the_url_always_comes_from_seen_jobs(self):
        cookie = self.session()
        resp = self.post("/requests/new", {"csrf": self.csrf(cookie), "kind": "apply", "job": KEY,
                                           "url": "https://evil.example/phish"}, cookie=cookie)
        self.assertEqual(self.status(resp), 303)
        self.assertEqual(self.queued()[0]["job"]["url"], "https://careers.acme.example/jobs/7")

    def test_queue_refusals_write_nothing(self):
        cookie = self.session()
        token = self.csrf(cookie)
        for fields in ({"csrf": token, "kind": "approve", "job": KEY}, {"csrf": token, "kind": "evaluate"},
                       {"csrf": token, "kind": "evaluate", "job": "old_expired"},
                       {"csrf": token, "kind": "evaluate", "job": HOSTILE_KEY + "x"},
                       {"csrf": token, "kind": "evaluate", "job": HOSTILE_KEY}):  # javascript: URL, nothing to fetch
            self.assertEqual(self.status(self.post("/requests/new", fields, cookie=cookie)), 409, fields)
        self.assertEqual(self.queued(), [])

    def test_post_guards(self):
        cookie = self.session()
        token = self.csrf(cookie)
        good = {"csrf": token, "kind": "rank"}
        other = self.server.auth.exchange  # a second session's token must not work for the first
        self.server.auth.used = False
        sid2 = other(self.token)
        cookie2 = f"jobos_session={sid2}"
        token2 = self.csrf(cookie2)
        cases = [
            (dict(fields=good, cookie=cookie, origin=None), 403),
            (dict(fields=good, cookie=cookie, origin="null"), 403),
            (dict(fields=good, cookie=cookie, origin="https://evil.example"), 403),
            (dict(fields=good, cookie=cookie, origin=f"http://127.0.0.1:{self.port}.evil"), 403),
            (dict(fields=good, cookie=cookie, extra=b"Sec-Fetch-Site: cross-site\r\n"), 403),
            (dict(fields=good, cookie=cookie, extra=b"Sec-Fetch-Site: same-site\r\n"), 403),
            (dict(fields=good, cookie=None), 403),
            (dict(fields=good, cookie="jobos_session=forged"), 403),
            (dict(fields={"csrf": "forged", "kind": "rank"}, cookie=cookie), 403),
            (dict(fields={"kind": "rank"}, cookie=cookie), 403),
            (dict(fields={"csrf": token2, "kind": "rank"}, cookie=cookie), 403),
            (dict(fields=good, cookie=cookie, host="evil.example"), 421),
            (dict(fields=good, cookie=cookie, ctype="application/json"), 400),
            (dict(fields=good, cookie=cookie, ctype="text/plain"), 400),
            (dict(fields=good, cookie=cookie, ctype=None), 400),
            (dict(body=b"csrf=" + token.encode() + b"&kind=rank&kind=evaluate", cookie=cookie), 400),
            (dict(body=b"csrf=" + token.encode() + b"&kind=rank&x=" + b"a" * 5000, cookie=cookie), 400),
            (dict(body="csrf=é".encode(), cookie=cookie), 400),
            (dict(body=b"", cookie=cookie), 400),
        ]
        for kwargs, expected in cases:
            path = kwargs.pop("path", "/requests/new")
            self.assertEqual(self.status(self.post(path, **kwargs)), expected, kwargs)
        for path in ("/", "/packages", "/requests", f"/?t={self.token}", "/requests/new/x"):
            self.assertEqual(self.status(self.post(path, good, cookie=cookie)), 404, path)
        self.assertEqual(self.queued(), [])
        # the same form with everything in place is accepted, from either allowed host name
        self.assertEqual(self.status(self.post("/requests/new", good, cookie=cookie)), 303)
        self.assertEqual(self.status(self.post("/requests/new", {"csrf": token2, "kind": "evaluate", "job": KEY},
                                               cookie=cookie2, origin=f"http://localhost:{self.port}",
                                               host=f"localhost:{self.port}",
                                               extra=b"Sec-Fetch-Site: same-origin\r\n")), 303)
        self.assertEqual(len(self.queued()), 2)

    def test_lying_content_length_cannot_hang_or_crash(self):
        cookie = self.session()
        resp = self.post("/requests/new", cookie=cookie, body=b"csrf=x", extra=b"")  # honest
        self.assertEqual(self.status(resp), 403)
        head = (f"POST /requests/new HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n"
                f"Cookie: {cookie}\r\nContent-Type: application/x-www-form-urlencoded\r\nContent-Length: 900\r\n\r\n")
        resp = self.raw(head.encode() + b"csrf=short")  # fewer bytes than promised: the 2 s timeout ends it
        self.assertIn(self.status(resp), (0, 400))
        self.assertEqual(self.queued(), [])

    def test_results_are_shown_as_escaped_text(self):
        doc = request_queue.create(self.root, "evaluate", KEY)
        request_queue.transition(self.root, doc["id"], "claim", by="claude-code")
        request_queue.transition(self.root, doc["id"], "complete", by="claude-code",
                                 result='# Fit\n<script>alert(1)</script>\n[x](javascript:alert(1)) <img src=x>\n')
        cookie = self.session()
        body = self.body(self.get(f"/requests/{doc['id']}", cookie=cookie))
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn("<script", body)
        self.assertNotIn("<img src=x", body)
        self.assertNotIn('href="javascript:', body)
        self.assertIn("<h3>Fit</h3>", body)

    def test_posting_links_show_the_whole_address(self):
        url = "https://careers.example/jobs/" + "a" * 60 + "?x=1&y=2"
        self.assertIn(f">{escape(url)}</a>", views.ext_link(url))
        self.assertNotIn("<a", views.ext_link("javascript:alert(1)"))

    def test_malformed_request_files_never_break_a_page(self):
        good = request_queue.create(self.root, "evaluate", KEY)
        bad = {"0" * 16: "{", "1" * 16: json.dumps({"id": "req_" + "1" * 16, "kind": "rank", "status": "queued", "history": []}),
               "2" * 16: json.dumps({**good, "id": "req_" + "2" * 16, "job": "text"}),
               "3" * 16: json.dumps({**good, "id": "req_" + "3" * 16, "history": ["x"]}),
               "4" * 16: json.dumps(good)[:80]}
        for rid, content in bad.items():
            (self.root / "requests" / f"req_{rid}.json").write_text(content, encoding="utf-8")
        cookie = self.session()
        for path in ("/", "/jobs", f"/jobs/{quote(KEY, safe='')}", "/requests", f"/requests/{good['id']}"):
            self.assertEqual(self.status(self.get(path, cookie=cookie)), 200, path)
        body = self.body(self.get("/requests", cookie=cookie))
        self.assertIn(good["id"], body)
        self.assertIn("5 malformed request file(s)", body)
        self.assertIn(f"req_{'0' * 16}.json", body)
        for rid, content in bad.items():
            self.assertEqual(self.status(self.get(f"/requests/req_{rid}", cookie=cookie)), 404)
            self.assertEqual((self.root / "requests" / f"req_{rid}.json").read_text(encoding="utf-8"), content)

    def fingerprint(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def test_queue_traffic_writes_only_requests_and_reaches_no_forbidden_action(self):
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
        targets += [(handoff, n) for n in ("check", "attest_open", "record_submitted", "record_failed")
                    if hasattr(handoff, n)]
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
            token = self.csrf(cookie)
            for kind, job in (("evaluate", KEY), ("apply", KEY), ("rank", None), ("evaluate", "initech_new-role")):
                fields = {"csrf": token, "kind": kind} | ({"job": job} if job else {})
                self.assertEqual(self.status(self.post("/requests/new", fields, cookie=cookie)), 303)
            rid = self.queued()[0]["id"]
            self.post(f"/requests/{rid}/cancel", {"csrf": token}, cookie=cookie)
            for path in ("/", "/jobs", f"/jobs/{quote(KEY, safe='')}", "/requests", f"/requests/{rid}"):
                self.get(path, cookie=cookie)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(calls, [])
        after = self.fingerprint()
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        self.assertTrue(changed)
        self.assertTrue(all(k.startswith("requests" + os.sep) for k in changed), changed)


if __name__ == "__main__":
    unittest.main()
