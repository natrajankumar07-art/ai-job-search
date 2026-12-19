"""Regression tests for tools/local_stack.py, the local development launcher.

Each class covers one hardening fix:
  1. socket folder permissions are checked on every start; the socket is owner-only
  2. the worker is supervised; when it stops, the API says so instead of leaving evaluations queued
  3. the password is only ever read at an interactive prompt
  4. paths with spaces work (PostgreSQL options and connection strings are quoted)
  5. the Unix socket path length is checked in bytes against the platform's sun_path size
The PostgreSQL integration test needs the server binaries and a non-root user, and is skipped otherwise.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO))

import local_stack as ls  # noqa: E402

ORIGIN = "http://127.0.0.1:4321"


def mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class TempDir(unittest.TestCase):
    def setUp(self):
        # Short base: socket paths are length-limited on macOS.
        self.base = Path(tempfile.mkdtemp(prefix="ls", dir="/tmp" if os.path.isdir("/tmp") else None))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)


# --- 1. socket folder permissions ---------------------------------------------------------------------------

class SocketFolderPermissions(TempDir):
    def test_new_folder_is_created_owner_only(self):
        folder = self.base / "new" / "pg"
        ls.ensure_private_dir(folder)
        self.assertEqual(mode(folder), 0o700)

    def test_existing_loose_folder_is_tightened(self):
        folder = self.base / "pg"
        folder.mkdir()
        os.chmod(folder, 0o755)
        notes = ls.ensure_private_dir(folder)
        self.assertEqual(mode(folder), 0o700)
        self.assertTrue(notes and "755" in notes[0])

    def test_folder_is_rechecked_when_the_server_is_already_running(self):
        """The old launcher only set 700 when it created the cluster; a later chmod went unnoticed."""
        folder = self.base / "pg"
        folder.mkdir(mode=0o700)
        (folder / "data").mkdir()
        (folder / "data" / "PG_VERSION").write_text("16")
        os.chmod(folder, 0o777)
        pg = ls.LocalPostgres(folder)
        with mock.patch.object(ls.LocalPostgres, "running", return_value=True), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertFalse(pg.start())
        self.assertEqual(mode(folder), 0o700)

    def test_symbolic_link_is_refused(self):
        real = self.base / "real"
        real.mkdir(mode=0o700)
        link = self.base / "link"
        link.symlink_to(real)
        with self.assertRaises(ls.LocalStackError):
            ls.ensure_private_dir(link)

    def test_folder_of_another_user_is_refused(self):
        folder = self.base / "pg"
        folder.mkdir(mode=0o700)
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ls.LocalStackError, "another user"):
                ls.ensure_private_dir(folder)

    def test_a_file_is_refused(self):
        path = self.base / "pg"
        path.write_text("")
        with self.assertRaises(ls.LocalStackError):
            ls.ensure_private_dir(path)

    def test_server_is_socket_only_and_owner_only(self):
        tokens = shlex.split(ls.LocalPostgres(self.base / "pg").server_options())
        self.assertIn("unix_socket_permissions=0700", tokens)
        self.assertIn("listen_addresses=", tokens)  # empty: no TCP listener

    def test_open_socket_is_reported(self):
        folder = self.base / "pg"
        folder.mkdir(mode=0o700)
        sock = ls.socket_path(folder)
        sock.write_text("")  # stands in for a socket left by the old launcher
        os.chmod(sock, 0o777)
        notes = ls.LocalPostgres(folder).check()
        self.assertTrue(any("open to other users" in n for n in notes))


# --- 2. worker supervision -----------------------------------------------------------------------------------

def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


class WorkerSupervision(unittest.TestCase):
    def supervisor(self, command, **kw):
        kw.setdefault("backoff", 0.05)
        kw.setdefault("poll", 0.02)
        sup = ls.WorkerSupervisor(command, env=dict(os.environ), cwd=REPO, **kw)
        self.addCleanup(sup.shutdown, 5)
        return sup

    def wait_for(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_worker_that_fails_at_start_is_reported_at_once(self):
        sup = self.supervisor(python("import sys; sys.exit(2)"))
        self.assertFalse(sup.start(grace=2))
        self.assertEqual(sup.status()["last_exit"], 2)
        self.assertFalse(sup.status()["running"])

    def test_worker_that_keeps_crashing_is_marked_stopped(self):
        stopped = []
        sup = self.supervisor(python("import time, sys; time.sleep(0.3); sys.exit(3)"), restarts=2,
                              on_stopped=lambda: stopped.append(True))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(sup.start(grace=0.1))
            self.assertTrue(self.wait_for(lambda: sup.status()["stopped"]), sup.status())
        status = sup.status()
        self.assertEqual((status["running"], status["last_exit"], status["restarts_used"]), (False, 3, 3))
        self.assertEqual(stopped, [True])
        self.assertIn("has stopped (exit 3)", err.getvalue())

    def test_worker_that_crashes_once_is_restarted(self):
        marker = Path(tempfile.mkdtemp()) / "crashed"
        self.addCleanup(shutil.rmtree, marker.parent, ignore_errors=True)
        code = (f"import os, sys, time\np = {str(marker)!r}\n"
                "time.sleep(0.2)\n"
                "if not os.path.exists(p):\n    open(p, 'w').close(); sys.exit(1)\n"
                "time.sleep(60)")
        sup = self.supervisor(python(code))
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertTrue(sup.start(grace=0.1))
            self.assertTrue(self.wait_for(lambda: sup.status()["restarts_used"] == 1 and sup.status()["running"]))
        time.sleep(0.4)
        self.assertEqual(sup.status()["running"], True)
        self.assertFalse(sup.status()["stopped"])

    def test_shutdown_terminates_the_worker(self):
        sup = self.supervisor(python("import time; time.sleep(60)"))
        self.assertTrue(sup.start(grace=0.1))
        proc = sup.proc
        sup.shutdown(5)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(sup.status()["running"])


class FakeSupervisor:
    def __init__(self, running=True, stopped=False):
        self.state = {"running": running, "stopped": stopped, "last_exit": None if running else 3, "restarts_used": 0}

    def status(self):
        return dict(self.state)


class WorkerGateWithTheRealApi(unittest.TestCase):
    """The gate sits inside the API's CORS and CSRF middleware, so its refusals are readable by the website
    and a cookie request without a CSRF token is still refused first."""

    def client(self, supervisor):
        from starlette.testclient import TestClient  # noqa: PLC0415

        from backend.api.app import create_app  # noqa: PLC0415
        from backend.api.auth import SessionAuthenticator  # noqa: PLC0415
        app = create_app(mock.MagicMock(), authenticator=SessionAuthenticator(), environment="development",
                         password_registration=False, web_origin=ORIGIN, ai_evaluation=True)
        ls.install_worker_gate(app, supervisor)
        return app, TestClient(app)

    def test_gate_is_innermost(self):
        app, _ = self.client(FakeSupervisor())
        self.assertEqual([m.cls.__name__ for m in app.user_middleware],
                         ["CORSMiddleware", "BaseHTTPMiddleware", "WorkerGate"])

    def test_new_evaluation_is_refused_when_worker_is_down(self):
        _, c = self.client(FakeSupervisor(running=False))
        r = c.post("/api/v1/evaluations", json={}, headers={"Origin": ORIGIN})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["error"]["code"], "worker_unavailable")
        self.assertIn("no evaluation was queued", r.json()["error"]["message"])
        self.assertEqual(r.headers.get("access-control-allow-origin"), ORIGIN)

    def test_ready_reports_unhealthy_worker(self):
        _, c = self.client(FakeSupervisor(running=False, stopped=True))
        r = c.get("/api/v1/ready", headers={"Origin": ORIGIN})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["checks"], {"worker": False})
        self.assertEqual(r.headers.get("access-control-allow-origin"), ORIGIN)

    def test_csrf_guard_still_runs_before_the_gate(self):
        _, c = self.client(FakeSupervisor(running=False))
        c.cookies.set("session", "x", path="/api/v1")
        r = c.post("/api/v1/evaluations", json={}, headers={"Origin": ORIGIN})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "csrf_failed"))

    def test_healthy_worker_changes_nothing(self):
        _, c = self.client(FakeSupervisor())
        r = c.post("/api/v1/evaluations", json={}, headers={"Origin": ORIGIN})
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (401, "unauthenticated"))
        self.assertEqual(c.get("/api/v1/health").json(), {"status": "ok"})

    def test_other_routes_pass_through_when_worker_is_down(self):
        _, c = self.client(FakeSupervisor(running=False, stopped=True))
        self.assertEqual(c.get("/api/v1/health").status_code, 200)
        self.assertEqual(c.get("/api/v1/evaluations").status_code, 401)  # the list is not gated


class WorkerGatePendingEvaluation(unittest.TestCase):
    PATH = "/api/v1/evaluations/0b1a2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"

    def call(self, supervisor, body: dict, status=200, path=PATH):
        async def inner(scope, receive, send):
            raw = json.dumps(body).encode()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": raw})

        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b""}

        scope = {"type": "http", "method": "GET", "path": path, "headers": []}
        asyncio.run(ls.WorkerGate(inner, supervisor)(scope, receive, send))
        return sent[0]["status"], json.loads(b"".join(m.get("body", b"") for m in sent[1:]))

    def test_pending_evaluation_is_reported_stuck_when_worker_stopped(self):
        status, body = self.call(FakeSupervisor(running=False, stopped=True), {"id": "e1", "status": "pending"})
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "worker_unavailable")
        self.assertEqual(body["error"]["details"]["evaluation_id"], "e1")

    def test_finished_evaluation_is_still_shown(self):
        row = {"id": "e1", "status": "succeeded", "result": {"score": 70}}
        self.assertEqual(self.call(FakeSupervisor(running=False, stopped=True), row), (200, row))

    def test_pending_evaluation_waits_while_worker_restarts(self):
        row = {"id": "e1", "status": "pending"}
        self.assertEqual(self.call(FakeSupervisor(running=False, stopped=False), row), (200, row))

    def test_error_answers_pass_through(self):
        err = {"error": {"code": "not_found"}}
        self.assertEqual(self.call(FakeSupervisor(running=False, stopped=True), err, status=404), (404, err))

    def test_gate_cannot_be_installed_after_start(self):
        app = mock.MagicMock(middleware_stack=object())
        with self.assertRaises(RuntimeError):
            ls.install_worker_gate(app, FakeSupervisor())


# --- 3. interactive password only ----------------------------------------------------------------------------

class InteractivePasswordOnly(TempDir):
    def tty(self, is_tty=True):
        return mock.Mock(isatty=mock.Mock(return_value=is_tty))

    def test_password_from_env_option_is_gone(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as caught:
            ls.parser().parse_args(["create-account", "--email", "a@b.co", "--name", "A", "--password-from-env"])
        self.assertEqual(caught.exception.code, 2)
        self.assertNotIn("LOCAL_ACCOUNT_PASSWORD", (REPO / "tools" / "local_stack.py").read_text())

    def test_no_terminal_no_password(self):
        prompt = mock.Mock()
        with self.assertRaisesRegex(ls.LocalStackError, "interactive terminal"):
            ls.prompt_password(prompt, self.tty(False))
        prompt.assert_not_called()

    def test_passwords_must_match(self):
        with self.assertRaisesRegex(ls.LocalStackError, "differ"):
            ls.prompt_password(mock.Mock(side_effect=["correct horse battery", "correct horse battery!"]), self.tty())

    def test_matching_passwords_are_returned(self):
        self.assertEqual(ls.prompt_password(mock.Mock(side_effect=["x" * 12, "x" * 12]), self.tty()), "x" * 12)

    def create(self, email, password):
        args = ls.parser().parse_args(["--dir", str(self.base / "pg"), "create-account", "--email", email,
                                       "--name", "Kumar"])
        with mock.patch.object(ls.LocalPostgres, "running", return_value=True), \
                mock.patch.object(ls, "database") as db, mock.patch.dict(os.environ, {"BACKEND_ENV": "development"}):
            try:
                ls.cmd_create_account(args, prompt=mock.Mock(side_effect=[password, password]), stdin=self.tty())
            finally:
                self.database = db

    def test_api_registration_rules_apply(self):
        for email, password in (("kumar@example.com", "short"), ("not-an-email", "long enough password")):
            with self.subTest(email=email):
                with self.assertRaisesRegex(ls.LocalStackError, "Not accepted"):
                    self.create(email, password)
                self.database.assert_not_called()

    def test_production_is_refused(self):
        with mock.patch.dict(os.environ, {"BACKEND_ENV": "production"}):
            with self.assertRaisesRegex(ls.LocalStackError, "development only"):
                ls.check_environment()


# --- 4. paths with spaces --------------------------------------------------------------------------------------

class PathsWithSpaces(TempDir):
    def test_connection_string_keeps_the_whole_folder(self):
        from psycopg2.extensions import parse_dsn  # noqa: PLC0415
        folder = self.base / "my local db"
        parsed = parse_dsn(ls.LocalPostgres(folder).dsn(user="jobsearch_app_login"))
        self.assertEqual(parsed["host"], str(folder))
        self.assertEqual(parsed["user"], "jobsearch_app_login")

    def test_server_options_quote_the_folder(self):
        folder = self.base / "it's a db"
        tokens = shlex.split(ls.LocalPostgres(folder).server_options())
        self.assertEqual(tokens[tokens.index("-k") + 1], str(folder))

    def test_relative_folder_becomes_absolute(self):
        self.assertTrue(ls.LocalPostgres(Path("rel dir")).dir.is_absolute())


# --- 5. socket path length ----------------------------------------------------------------------------------------

class SocketPathLength(TempDir):
    def folder_for(self, socket_bytes: int) -> Path:
        """A folder whose socket path is exactly socket_bytes long."""
        name = f"/.s.PGSQL.{ls.PORT}"
        return Path("/" + "a" * (socket_bytes - len(name) - 1))

    def test_macos_limit_is_103_bytes_plus_nul(self):
        ls.check_socket_path_length(self.folder_for(103), limit=104)
        with self.assertRaisesRegex(ls.LocalStackError, "104 bytes"):
            ls.check_socket_path_length(self.folder_for(104), limit=104)

    def test_old_90_character_folder_limit_was_too_loose(self):
        folder = Path("/" + "a" * 89)  # 90 characters: accepted before, 105-byte socket path
        self.assertEqual(len(str(folder)), 90)
        with self.assertRaises(ls.LocalStackError):
            ls.check_socket_path_length(folder, limit=104)

    def test_length_is_counted_in_bytes(self):
        folder = Path("/" + "é" * 44)  # 45 characters, 89 bytes
        with self.assertRaises(ls.LocalStackError):
            ls.check_socket_path_length(folder, limit=104)

    def test_platform_limits(self):
        try:
            for platform, expected in (("darwin", 104), ("linux", 108), ("freebsd14", 104)):
                with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                    self.assertEqual(importlib.reload(ls).SUN_PATH_BYTES, expected)
        finally:
            importlib.reload(ls)

    def test_nothing_is_created_for_a_too_long_folder(self):
        folder = self.base / ("x" * 120)
        with self.assertRaises(ls.LocalStackError):
            ls.LocalPostgres(folder).check()
        self.assertFalse(folder.exists())


# --- integration: a real cluster in a folder with a space ------------------------------------------------------

def _server_available() -> bool:
    try:
        ls.pg_bin("initdb")
        ls.pg_bin("pg_ctl")
    except ls.LocalStackError:
        return False
    return os.geteuid() != 0  # initdb refuses to run as root


@unittest.skipUnless(_server_available(), "needs PostgreSQL server binaries and a non-root user")
class RealClusterInFolderWithSpace(TempDir):
    def test_start_connect_tighten_and_stop(self):
        import psycopg2  # noqa: PLC0415
        folder = self.base / "pg data"
        pg = ls.LocalPostgres(folder)
        self.addCleanup(pg.stop)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertTrue(pg.start())
        sock = ls.socket_path(folder)
        self.assertTrue(stat.S_ISSOCK(os.lstat(sock).st_mode))
        self.assertEqual(mode(sock), 0o700)
        self.assertEqual(mode(folder), 0o700)
        conn = psycopg2.connect(pg.dsn())
        with conn, conn.cursor() as cur:
            cur.execute("SHOW listen_addresses")
            self.assertEqual(cur.fetchone()[0], "")
        conn.close()
        os.chmod(folder, 0o755)  # loosened while the server runs
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertFalse(pg.start())
        self.assertEqual(mode(folder), 0o700)


if __name__ == "__main__":
    unittest.main()
