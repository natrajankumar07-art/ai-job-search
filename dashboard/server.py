#!/usr/bin/env python3
"""Local-only dashboard for AI Job Search (Phases 2-5).

Run:  python3 dashboard/server.py [--port 8765] [--open]

Security model (local machine only):
  - binds to 127.0.0.1 only; there is no option to listen on another interface;
  - a fresh random login link per run, printed once in the terminal and valid
    for one use. It is exchanged for a separate random session cookie
    (HttpOnly, SameSite=Strict, 8 hours); every request without one gets 403;
  - a foreign Origin or a cross-site/same-site Sec-Fetch-Site gets 403;
  - the Host header must be 127.0.0.1:<port> or localhost:<port> (blocks DNS
    rebinding from a web page in another tab);
  - GET and HEAD read. POST is accepted on exactly three paths: two only write a
    request file through tools/request_queue (queue a request, cancel a queued
    one); /agent/decide records a demo decision in memory only (dashboard/agent.py,
    synthetic data, simulated result, nothing written or sent). A POST must carry the session cookie, an Origin
    header equal to this server's own origin, no cross-site Sec-Fetch-Site,
    a per-session CSRF token, a form content type and a small body. Every
    other method is 405;
  - strict Content-Security-Policy (no scripts at all; forms may post only
    to this origin), no-store caching, referrer only to this origin (so the
    browser sends a real Origin header on our own forms), no framing;
  - no file serving: no document, approval code or outbox path is reachable.
The dashboard cannot approve, send email or submit an application. Queued work
runs only when you start /process-requests in Claude Code.
"""

from __future__ import annotations

import argparse
import hmac
import re
import secrets
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard import agent, agent_views, services, views  # noqa: E402

HOST = "127.0.0.1"
COOKIE = "jobos_session"
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
PACKAGE_ROUTE = re.compile(r"^/packages/(pkg_[0-9a-f]{16})/(\d{1,4})$")
APPLICATION_ROUTE = re.compile(r"^/pipeline/(app_[0-9a-f]{12})$")
JOB_ROUTE = re.compile(r"^/jobs/([^/]{1,600})$")
REQUEST_ROUTE = re.compile(r"^/requests/(req_[0-9a-f]{16})$")
CANCEL_ROUTE = re.compile(r"^/requests/(req_[0-9a-f]{16})/cancel$")
AGENT_JOB_ROUTE = re.compile(r"^/agent/job/(j[0-9]{2})$")
FORM_TYPE = "application/x-www-form-urlencoded"
BODY_MAX = 4096
DECISION_BODY_MAX = 16384  # a full-length goal travels in the agent's decision form


SESSION_SECONDS = 8 * 3600


class Auth:
    """One-time login link plus separate, expiring session cookies."""

    def __init__(self, login_token: str):
        self.login = login_token.encode("utf-8")
        self.used = False
        self.sessions: dict[bytes, tuple[float, str]] = {}  # session id -> (expiry, CSRF token)
        self.lock = threading.Lock()

    def exchange(self, supplied: str) -> str | None:
        with self.lock:
            if self.used or not hmac.compare_digest(supplied.encode("utf-8", "replace"), self.login):
                return None
            self.used = True
            sid = secrets.token_urlsafe(32)
            self.sessions[sid.encode()] = (time.time() + SESSION_SECONDS, secrets.token_urlsafe(32))
            return sid

    def csrf(self, sid: str) -> str | None:
        """The CSRF token of a live session, or None."""
        key = sid.encode("utf-8", "replace")
        with self.lock:
            for known, (expiry, token) in list(self.sessions.items()):
                if expiry < time.time():
                    del self.sessions[known]
                elif hmac.compare_digest(key, known):
                    return token
        return None

    def valid(self, sid: str) -> bool:
        return self.csrf(sid) is not None


def _agent_run(query: str) -> dict | None:
    """Agent inputs come from the query string; a run is recomputed, never stored."""
    params = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True, max_num_fields=8).items()}
    goal, q = params.get("goal", "").strip(), params.get("q", "").strip()
    location, etype = params.get("location", ""), params.get("type", "")
    if not params:  # a submitted form with every field blank is still a run: no goal, no filters
        return None
    return agent.run(goal, q, location, etype)


def make_handler(workspace: services.Workspace, auth: Auth, port_ref: list, timeout: float):
    decisions = agent.Decisions()  # this server run only
    class Handler(BaseHTTPRequestHandler):
        server_version = "JobSearchOS"
        sys_version = ""

        # ---------------------------------------------------- guards
        def _origins(self) -> tuple[str, str]:
            port = port_ref[0]
            return f"127.0.0.1:{port}", f"localhost:{port}"

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in self._origins()

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is not None and origin not in tuple(f"http://{o}" for o in self._origins()):
                return False
            return self.headers.get("Sec-Fetch-Site", "") not in ("cross-site", "same-site")

        def _csrf(self) -> str | None:
            """The session's CSRF token when the request carries a live session cookie."""
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
            except CookieError:
                return None
            if COOKIE not in cookie or not cookie[COOKIE].value:
                return None
            return auth.csrf(cookie[COOKIE].value)

        def _authorised(self) -> bool:
            return self._csrf() is not None

        def _post_origin_ok(self) -> bool:
            """A change needs positive proof it came from our own page, not just the absence of a foreign one."""
            if self.headers.get("Origin") not in tuple(f"http://{o}" for o in self._origins()):
                return False
            return self.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"

        def _send(self, status: int, body: str = "", ctype: str = "text/html; charset=utf-8", extra=None):
            data = body.encode("utf-8")
            if getattr(self, "request_version", None) == "HTTP/0.9":
                # The stdlib omits every header for HTTP/0.9 (also its label for a garbled request line);
                # answer as HTTP/1.0 so even that reply carries the security headers.
                self.request_version = "HTTP/1.0"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_error(self, code, message=None, explain=None):  # stdlib error pages get our headers too
            self.close_connection = True
            try:
                phrase = HTTPStatus(code).phrase
            except ValueError:
                phrase = "Error"
            self._send(code, f"{code} {phrase}", "text/plain; charset=utf-8")

        def log_message(self, fmt, *args):  # never log the query string (it can carry the token)
            path = urlsplit(getattr(self, "path", "") or "").path
            status = args[1] if len(args) > 1 else ""
            sys.stderr.write(f"{getattr(self, 'command', '') or '-'} {path[:200]} {status}\n")

        # ---------------------------------------------------- methods
        def do_GET(self):
            try:
                self._handle()
            except Exception as exc:  # fail closed, no traceback, no data
                sys.stderr.write(f"dashboard error: {type(exc).__name__}\n")
                self._send(500, "Internal error", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def _handle(self):
            if not self._host_ok():
                return self._send(421, "Misdirected request", "text/plain; charset=utf-8")
            if not self._origin_ok():
                return self._send(403, "Cross-site request refused", "text/plain; charset=utf-8")
            parts = urlsplit(self.path)
            supplied = parse_qs(parts.query).get("t", [""])[0]
            if supplied:
                sid = auth.exchange(supplied)
                if sid:
                    return self._send(303, "", extra={
                        "Location": "/",
                        "Set-Cookie": f"{COOKIE}={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_SECONDS}"})
                if self._authorised():
                    return self._send(303, "", extra={"Location": "/"})
                return self._send(403, views.forbidden())
            if not self._authorised():
                return self._send(403, views.forbidden())
            self._query = parts.query
            self._route(parts.path)

        def _refuse(self):
            self._send(405, "Method not allowed", "text/plain; charset=utf-8", {"Allow": "GET, HEAD, POST"})

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = do_CONNECT = _refuse

        def do_POST(self):
            try:
                self._handle_post()
            except Exception as exc:  # fail closed, no traceback, no data
                sys.stderr.write(f"dashboard error: {type(exc).__name__}\n")
                self._send(500, "Internal error", "text/plain; charset=utf-8")

        def _form(self, limit: int = BODY_MAX) -> dict | None:
            ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return None
            if ctype != FORM_TYPE or not 0 < length <= limit:
                return None
            try:
                raw = self.rfile.read(length)
            except OSError:  # includes the handler timeout on a body shorter than its Content-Length
                return None
            if len(raw) != length:
                return None
            try:
                fields = parse_qs(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=8)
            except (UnicodeDecodeError, ValueError):
                return None
            if any(len(v) != 1 for v in fields.values()):
                return None
            return {k: v[0] for k, v in fields.items()}

        def _handle_post(self):
            self.close_connection = True
            if not self._host_ok():
                return self._send(421, "Misdirected request", "text/plain; charset=utf-8")
            if not self._post_origin_ok():
                return self._send(403, "Cross-site request refused", "text/plain; charset=utf-8")
            csrf = self._csrf()
            if csrf is None:
                return self._send(403, views.forbidden())
            path = urlsplit(self.path).path
            cancel = CANCEL_ROUTE.match(path)
            if path not in ("/requests/new", "/agent/decide") and not cancel:
                return self._send(404, views.not_found())
            form = self._form(DECISION_BODY_MAX if path == "/agent/decide" else BODY_MAX)
            if form is None:
                return self._send(400, "Bad form", "text/plain; charset=utf-8")
            if not hmac.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
                return self._send(403, views.message("Expired form", "Reload the page and try again.", "/"))
            if path == "/agent/decide":
                entry = decisions.record_decision(form.get("job", ""), form.get("decision", ""))
                if entry is None:
                    return self._send(409, views.message("Not recorded", "That action is not available.", "/agent"))
                back = {k: form[k][:agent.MAX_GOAL] for k in ("goal", "q", "location", "type") if form.get(k)} or {"run": "1"}
                return self._send(303, "", extra={"Location": "/agent?" + urlencode(back) + "#summary"})
            try:
                if cancel:
                    doc = workspace.cancel(cancel.group(1))
                else:
                    doc = workspace.queue(form.get("kind", ""), form.get("job") or None)
            except services.request_queue.QueueError as exc:
                return self._send(409, views.message("Not queued", str(exc)))
            self._send(303, "", extra={"Location": f"/requests/{doc['id']}"})

        # ---------------------------------------------------- routes
        def _route(self, path: str):
            ws = workspace
            if path == "/static/app.css":
                return self._send(200, views.CSS, "text/css; charset=utf-8")
            csrf = self._csrf() or ""
            if path == "/":
                return self._send(200, views.overview(ws.pipeline(), ws.packages(), ws.audit(), ws.profile(),
                                                      ws.jobs(), ws.requests()))
            if path == "/agent":
                return self._send(200, agent_views.agent_page(_agent_run(self._query), csrf, decisions))
            m = AGENT_JOB_ROUTE.match(path)
            if m and agent.job(m.group(1)):
                run = _agent_run(self._query) or agent.run()
                return self._send(200, agent_views.job_page(agent.evaluate(agent.job(m.group(1))), run, csrf, decisions))
            if path == "/jobs":
                return self._send(200, views.jobs(ws.jobs(), csrf))
            if path == "/requests":
                return self._send(200, views.requests(ws.requests(), csrf))
            if path == "/pipeline":
                return self._send(200, views.pipeline(ws.pipeline()))
            if path == "/packages":
                return self._send(200, views.packages(ws.packages()))
            if path == "/audit":
                return self._send(200, views.audit(ws.audit()))
            if path == "/profile":
                return self._send(200, views.profile(ws.profile()))
            m = PACKAGE_ROUTE.match(path)
            if m:
                pkg = ws.package(m.group(1), int(m.group(2)))
                if pkg:
                    return self._send(200, views.package_detail(pkg))
            m = APPLICATION_ROUTE.match(path)
            if m:
                row = ws.application(m.group(1))
                if row:
                    return self._send(200, views.application_detail(row))
            m = JOB_ROUTE.match(path)
            if m:
                try:
                    key = unquote(m.group(1), errors="strict")
                except UnicodeDecodeError:
                    key = ""
                job = ws.job(key)
                if job:
                    return self._send(200, views.job_detail(job, csrf))
            m = REQUEST_ROUTE.match(path)
            if m:
                req = ws.request(m.group(1))
                if req:
                    return self._send(200, views.request_detail(req, csrf))
            self._send(404, views.not_found())

    Handler.timeout = timeout
    return Handler


def create_server(workspace: services.Workspace, port: int = 8765, token: str | None = None, timeout: float = 30):
    """Build (not start) the server. Returns (server, login token). Port 0 picks a free port."""
    token = token or secrets.token_urlsafe(32)
    port_ref = [port]
    auth = Auth(token)
    server = ThreadingHTTPServer((HOST, port), make_handler(workspace, auth, port_ref, timeout))
    server.auth = auth
    port_ref[0] = server.server_address[1]
    return server, token


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local AI Job Search dashboard (127.0.0.1 only).")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    args = ap.parse_args(argv)
    server, token = create_server(services.Workspace(), args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={token}"
    print("AI Job Search OS dashboard (local only)")
    print(f"Open: {url}")
    print("This link works once and starts an 8-hour session. Do not share it. Press Ctrl+C to stop.")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
