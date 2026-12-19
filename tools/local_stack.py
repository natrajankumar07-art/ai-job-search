"""Run the whole AI Job Search OS stack on this computer: PostgreSQL, the API and the worker.

    python3 tools/local_stack.py run [--provider groq-free|anthropic|none]
    python3 tools/local_stack.py create-account --email you@example.com --name "Your Name"   # second terminal

Then, in b12/local:  npm install && npm run dev   and open http://127.0.0.1:4321

What this is:
- A persistent local PostgreSQL cluster (default ~/.ai-job-search/pg) on a Unix socket only, no TCP port.
  Logins on that socket need no password, so the socket is the boundary: its folder must belong to you and
  allow nobody else (checked and tightened on every start), and the socket itself is created owner-only.
  The repository's migrations are applied unchanged, with the same login roles as production.
- The API from backend.api.app.create_app, unchanged, in the development environment, on 127.0.0.1 only,
  with session (password) authentication and one allowed website origin (the local workspace build).
- The worker from backend.app.worker, unchanged, as a supervised child process with the provider you choose.
  If it exits it is restarted a few times; once it stops for good, /api/v1/ready reports it, new AI evaluations
  are refused with a clear error, and a queued evaluation the page asks about is reported as stuck rather
  than shown as waiting. Queued work stays in the database and runs after a restart.
  groq-free reads GROQ_API_KEY and GROQ_FREE_PLAN=1 from your environment; anthropic reads ANTHROPIC_API_KEY.
  This script never reads, prints or stores a key.
- Accounts: the API's password registration needs an email provider that does not exist yet, so it stays
  switched off. create-account creates and activates one real account through the same database functions
  the API uses (auth_register_pending, auth_activate). It asks for the password at a terminal prompt only.

Nothing here is synthetic and nothing is seeded: the account, the profile, the postings and the evaluations
are whatever you create. Refuses to run with BACKEND_ENV=production.
"""

from __future__ import annotations

import argparse
import getpass
import glob
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_DIR = Path(os.environ.get("AI_JOB_SEARCH_LOCAL_DIR", Path.home() / ".ai-job-search" / "pg"))
PORT, DBNAME = 54330, "jobsearch"
WEB_ORIGIN = "http://127.0.0.1:4321"
# sockaddr_un.sun_path, including its terminating NUL byte.
SUN_PATH_BYTES = 104 if sys.platform == "darwin" or "bsd" in sys.platform else 108
WORKER_START_GRACE = 1.5         # seconds: a worker that exits this early is misconfigured; stop at once
WORKER_RESTARTS, WORKER_WINDOW = 3, 300.0  # at most this many restarts within this many seconds
EVALUATION_PATH = re.compile(r"^/api/v1/evaluations/[0-9a-fA-F-]{36}$")


class LocalStackError(SystemExit):
    """A refusal with a message for the person running the launcher."""


def pg_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for pattern in ("/usr/lib/postgresql/*/bin", "/opt/homebrew/opt/postgresql@*/bin", "/opt/homebrew/bin",
                    "/usr/local/opt/postgresql@*/bin", "/Applications/Postgres.app/Contents/Versions/*/bin"):
        for folder in sorted(glob.glob(pattern), reverse=True):
            if os.access(os.path.join(folder, name), os.X_OK):
                return os.path.join(folder, name)
    raise LocalStackError(f"PostgreSQL server program '{name}' not found. "
                          "Install PostgreSQL 13+ (e.g. brew install postgresql@16).")


def socket_path(folder: Path, port: int = PORT) -> Path:
    return folder / f".s.PGSQL.{port}"


def check_socket_path_length(folder: Path, port: int = PORT, limit: int = SUN_PATH_BYTES) -> None:
    """The socket's full path, in bytes, plus its NUL terminator must fit in sun_path."""
    needed = len(os.fsencode(socket_path(folder, port))) + 1
    if needed > limit:
        raise LocalStackError(
            f"The PostgreSQL socket path would be {needed - 1} bytes, but this system allows at most {limit - 1}: "
            f"{socket_path(folder, port)}\nChoose a shorter folder with --dir or AI_JOB_SEARCH_LOCAL_DIR.")


def ensure_private_dir(folder: Path) -> list[str]:
    """Create the socket folder owner-only, or check an existing one: a real directory (not a link),
    owned by the current user, with no access for group or others. Loose permissions are tightened.
    Returns notes about what was changed."""
    notes = []
    if not os.path.lexists(folder):
        folder.mkdir(parents=True, mode=0o700)
    info = os.lstat(folder)
    if stat.S_ISLNK(info.st_mode):
        raise LocalStackError(f"{folder} is a symbolic link; use a real folder for the database socket")
    if not stat.S_ISDIR(info.st_mode):
        raise LocalStackError(f"{folder} is not a folder")
    if info.st_uid != os.getuid():
        raise LocalStackError(f"{folder} belongs to another user (uid {info.st_uid}); "
                              "the database socket folder must be yours")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        os.chmod(folder, 0o700)
        notes.append(f"Tightened {folder} from {mode:o} to 700: nobody else may reach the database socket.")
    if stat.S_IMODE(os.lstat(folder).st_mode) & 0o077:
        raise LocalStackError(f"Could not restrict {folder} to its owner")
    return notes


class LocalPostgres:
    def __init__(self, folder: Path):
        # Absolute, so the socket folder never depends on the working directory; not resolved, so the
        # path checked is the path PostgreSQL binds.
        self.dir = Path(folder).expanduser().absolute()
        self.data = self.dir / "data"
        self.env = {**os.environ, "LC_ALL": "C", "LANG": "C"}

    def dsn(self, user: str = "postgres", dbname: str = DBNAME) -> str:
        from psycopg2.extensions import make_dsn  # noqa: PLC0415  (quotes values with spaces correctly)
        return make_dsn(host=str(self.dir), port=PORT, dbname=dbname, user=user)

    def server_options(self) -> str:
        """Options for `pg_ctl -o`, which a shell splits: every path is quoted."""
        return " ".join(["-k", shlex.quote(str(self.dir)), "-c", "listen_addresses=''",
                         "-c", "unix_socket_permissions=0700", "-p", str(PORT), "-c", "lock_timeout=30s"])

    def check(self) -> list[str]:
        """Run before every start or connection, whether or not the server is already running."""
        check_socket_path_length(self.dir)
        notes = ensure_private_dir(self.dir)
        sock = socket_path(self.dir)
        if os.path.lexists(sock):
            info = os.lstat(sock)
            if info.st_uid != os.getuid():
                raise LocalStackError(f"{sock} belongs to another user")
            if stat.S_IMODE(info.st_mode) & 0o077:
                notes.append(f"{sock} is open to other users ({stat.S_IMODE(info.st_mode):o}); the 700 folder "
                             "still blocks them. Restart the database to recreate the socket owner-only.")
        return notes

    def running(self) -> bool:
        return subprocess.run([pg_bin("pg_ctl"), "-D", str(self.data), "status"], env=self.env,
                              capture_output=True).returncode == 0

    def _run(self, command: list[str]) -> None:
        done = subprocess.run(command, env=self.env, capture_output=True, text=True)
        if done.returncode:
            log = self.dir / "log"
            tail = log.read_text(errors="replace")[-2000:] if log.exists() else ""
            raise LocalStackError(f"{Path(command[0]).name} failed:\n{done.stderr or done.stdout}{tail}")

    def start(self) -> bool:
        """Create the cluster on first use and start it. True if this call started it."""
        for note in self.check():
            print(note, flush=True)
        if self.running():
            return False
        if not (self.data / "PG_VERSION").exists():
            self._run([pg_bin("initdb"), "-D", str(self.data), "-U", "postgres", "--auth=trust", "-E", "UTF8",
                       "--locale=C"])
        # Unix socket only (no TCP listener), owner-only, in a folder only you can open.
        self._run([pg_bin("pg_ctl"), "-D", str(self.data), "-l", str(self.dir / "log"), "-w",
                   "-o", self.server_options(), "start"])
        import psycopg2  # noqa: PLC0415
        conn = psycopg2.connect(self.dsn(dbname="postgres"))
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DBNAME,))
            if cur.fetchone() is None:
                cur.execute(f'CREATE DATABASE "{DBNAME}"')
        conn.close()
        return True

    def stop(self) -> None:
        subprocess.run([pg_bin("pg_ctl"), "-D", str(self.data), "-m", "fast", "stop"], env=self.env,
                       capture_output=True, check=False)


def migrate(pg: LocalPostgres) -> list[str]:
    import psycopg2  # noqa: PLC0415

    from backend.db import migrate as m  # noqa: PLC0415
    conn = psycopg2.connect(pg.dsn())
    try:
        return m.migrate(conn)
    finally:
        conn.close()


def database(pg: LocalPostgres, *, worker: bool = False):
    from backend.app.db import Database  # noqa: PLC0415
    login = lambda name: pg.dsn(user=f"jobsearch_{name}_login")
    kwargs = {"worker_dsn": login("worker")} if worker else {"auth_dsn": login("auth")}
    return Database(login("app"), verify_logins=True, **kwargs)


def check_environment() -> None:
    from backend.app.environment import backend_environment  # noqa: PLC0415
    os.environ.setdefault("BACKEND_ENV", "development")
    if backend_environment() == "production":
        raise LocalStackError("local_stack is for development only; unset BACKEND_ENV=production")


# --- worker supervision -----------------------------------------------------------------------------------

class WorkerSupervisor:
    """Keeps the worker running and records when it cannot.

    running: a worker process is alive now. stopped: it exited more often than the restart budget allows
    and will not be started again; queued jobs wait in the database for the next launch."""

    def __init__(self, command: list[str], *, env: dict, cwd: Path, restarts: int = WORKER_RESTARTS,
                 window: float = WORKER_WINDOW, backoff: float = 2.0, poll: float = 1.0,
                 on_stopped=None, spawn=subprocess.Popen):
        self.command, self.env, self.cwd = command, env, cwd
        self.restarts, self.window, self.backoff, self.poll = restarts, window, backoff, poll
        self.on_stopped, self.spawn = on_stopped, spawn
        self.lock = threading.Lock()
        self.proc = None
        self.running = False
        self.stopped = False
        self.last_exit: int | None = None
        self.exits: list[float] = []
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, grace: float = WORKER_START_GRACE) -> bool:
        """Start the first worker. False if it exits within the grace period (a configuration error)."""
        self._launch()
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                with self.lock:
                    self.running, self.last_exit = False, self.proc.returncode
                return False
            time.sleep(0.05)
        self._thread = threading.Thread(target=self._watch, name="worker-supervisor", daemon=True)
        self._thread.start()
        return True

    def _launch(self) -> None:
        proc = self.spawn(self.command, cwd=self.cwd, env=self.env)
        with self.lock:
            self.proc, self.running = proc, True

    def _watch(self) -> None:
        while not self._halt.wait(self.poll):
            code = self.proc.poll()
            if code is None:
                continue
            now = time.monotonic()
            with self.lock:
                self.running, self.last_exit = False, code
                self.exits = [t for t in self.exits if now - t < self.window] + [now]
                give_up = len(self.exits) > self.restarts
                self.stopped = give_up
            if give_up:
                print(f"\n*** The worker has stopped (exit {code}) after {self.restarts} restarts. AI evaluations "
                      "are now refused and /api/v1/ready reports unhealthy. Queued evaluations stay in the "
                      "database and run when you restart this launcher. ***\n", file=sys.stderr, flush=True)
                if self.on_stopped:
                    self.on_stopped()
                return
            delay = self.backoff * (2 ** (len(self.exits) - 1))
            print(f"The worker exited (code {code}); restarting in {delay:g}s "
                  f"({len(self.exits)} of {self.restarts}).", file=sys.stderr, flush=True)
            if self._halt.wait(delay):
                return
            self._launch()

    def status(self) -> dict:
        with self.lock:
            return {"running": self.running, "stopped": self.stopped, "last_exit": self.last_exit,
                    "restarts_used": len(self.exits)}

    def shutdown(self, timeout: float = 10) -> None:
        self._halt.set()
        if self._thread:
            self._thread.join(timeout)
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout)
        with self.lock:
            self.running = False


class WorkerGate:
    """ASGI middleware placed innermost in the API's own middleware, so CORS and the CSRF guard still run
    first and the website can read its refusals. Only acts on the AI evaluation paths and /ready."""

    def __init__(self, app, supervisor: WorkerSupervisor):
        self.app, self.supervisor = app, supervisor

    @staticmethod
    async def _json(send, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    def _refusal(self, message: str, **details) -> dict:
        return {"error": {"code": "worker_unavailable", "message": message,
                          "details": {"worker": self.supervisor.status(), **details}}}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope["path"], scope["method"]
        worker = self.supervisor.status()
        if path == "/api/v1/ready" and method == "GET" and not worker["running"]:
            return await self._json(send, 503, {"status": "unhealthy", "checks": {"worker": False},
                                                "worker": worker})
        if path == "/api/v1/evaluations" and method == "POST" and not worker["running"]:
            return await self._json(send, 503, self._refusal(
                "The AI worker is not running, so no evaluation was queued. "
                "Restart tools/local_stack.py and try again."))
        if method == "GET" and EVALUATION_PATH.match(path) and worker["stopped"]:
            return await self._pending_is_stuck(scope, receive, send)
        return await self.app(scope, receive, send)

    async def _pending_is_stuck(self, scope, receive, send):
        """Pass the API's answer through unless it is a pending evaluation that no worker will pick up."""
        start, chunks = {}, []

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            else:
                chunks.append(message.get("body", b""))

        await self.app(scope, receive, capture)
        body = b"".join(chunks)
        if start.get("status") == 200:
            try:
                row = json.loads(body)
            except ValueError:
                row = None
            if isinstance(row, dict) and row.get("status") == "pending":
                return await self._json(send, 503, self._refusal(
                    "The AI worker has stopped, so this evaluation is still queued. It runs when you restart "
                    "tools/local_stack.py.", evaluation_id=row.get("id")))
        await send(start)
        await send({"type": "http.response.body", "body": body})


def install_worker_gate(app, supervisor: WorkerSupervisor) -> None:
    from starlette.middleware import Middleware  # noqa: PLC0415
    if app.middleware_stack is not None:
        raise RuntimeError("install the worker gate before the API serves a request")
    app.user_middleware.append(Middleware(WorkerGate, supervisor=supervisor))


def queued_evaluations(pg: LocalPostgres) -> int | None:
    import psycopg2  # noqa: PLC0415
    try:
        conn = psycopg2.connect(pg.dsn())
        with conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM background_jobs WHERE kind = 'evaluate_fit' "
                        "AND status IN ('queued', 'running')")
            return cur.fetchone()[0]
    except Exception:  # noqa: BLE001 - only a count for the message
        return None


# --- commands ---------------------------------------------------------------------------------------------

def cmd_run(args) -> int:
    check_environment()
    import uvicorn  # noqa: PLC0415

    from backend.api.app import create_app  # noqa: PLC0415
    from backend.api.auth import SessionAuthenticator  # noqa: PLC0415
    pg = LocalPostgres(args.dir)
    started = pg.start()
    applied = migrate(pg)
    print(f"PostgreSQL: {pg.dir} (socket only, owner-only, port {PORT}); "
          f"migrations applied now: {applied or 'none pending'}")
    env = {**os.environ, "BACKEND_ENV": os.environ["BACKEND_ENV"],
           "APP_DATABASE_URL": pg.dsn(user="jobsearch_app_login"),
           "WORKER_DATABASE_URL": pg.dsn(user="jobsearch_worker_login")}
    env.pop("DATABASE_URL", None)  # the worker must use its own logins, never the superuser

    def stopped():
        count = queued_evaluations(pg)
        if count:
            print(f"*** {count} AI evaluation(s) are waiting in the queue. ***", file=sys.stderr, flush=True)

    supervisor = WorkerSupervisor([sys.executable, "-m", "backend.app.worker", "--loop", "--idle", "2",
                                   "--provider", args.provider], env=env, cwd=ROOT, on_stopped=stopped)
    if not supervisor.start():
        print(f"The worker stopped at start (exit {supervisor.status()['last_exit']}); see the message above.",
              file=sys.stderr)
        if started:
            pg.stop()
        return 1
    db = database(pg)
    app = create_app(db, authenticator=SessionAuthenticator(), environment=os.environ["BACKEND_ENV"],
                     password_registration=False, web_origin=args.web_origin,
                     ai_evaluation=args.provider != "none")
    install_worker_gate(app, supervisor)
    print(f"API: http://127.0.0.1:{args.port}/api/v1  (website origin allowed: {args.web_origin})\n"
          f"Worker: pid {supervisor.proc.pid}, provider {args.provider}, supervised\n"
          f"Workspace: cd b12/local && npm run dev, then open {args.web_origin}\n"
          "Ctrl+C stops the API and worker; the database is kept.", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    except KeyboardInterrupt:
        pass
    finally:
        supervisor.shutdown()
        db.close()
        if started and not args.keep_running:
            pg.stop()
    return 0


def prompt_password(prompt=getpass.getpass, stdin=None) -> str:
    """Ask twice at an interactive terminal, without echo. Never read from a pipe, file or variable."""
    stdin = stdin or sys.stdin
    if not stdin.isatty():
        raise LocalStackError("create-account asks for the password at an interactive terminal; "
                              "run it in a terminal (no pipe or redirect)")
    password = prompt("Password (12-1024 characters): ")
    if password != prompt("Repeat password: "):
        raise LocalStackError("The passwords differ")
    return password


def cmd_create_account(args, prompt=getpass.getpass, stdin=None) -> int:
    check_environment()
    from pydantic import ValidationError  # noqa: PLC0415

    from backend.api import schemas  # noqa: PLC0415
    from backend.api.auth import hash_password, new_session_token, session_digest  # noqa: PLC0415
    pg = LocalPostgres(args.dir)
    for note in pg.check():
        print(note)
    if not pg.running():
        raise LocalStackError("PostgreSQL is not running: start `python3 tools/local_stack.py run` first")
    password = prompt_password(prompt, stdin)
    try:  # the API's own registration rules: email shape, name and password length
        data = schemas.Register(email=args.email, display_name=args.name, password=password)
    except ValidationError as exc:
        fields = ", ".join(str(e["loc"][0]) for e in exc.errors())
        raise LocalStackError(f"Not accepted ({fields}): use a valid email, a name, and 12-1024 characters") from None
    db = database(pg)
    try:
        token = new_session_token()
        with db.auth() as cur:
            cur.execute("SELECT auth_register_pending(%s,%s,%s,%s)",
                        (data.email, data.display_name, hash_password(data.password), session_digest(token)))
        with db.auth() as cur:
            cur.execute("SELECT auth_activate(%s) AS org", (session_digest(token),))
            org = cur.fetchone()["org"]
    finally:
        db.close()
    if not org:
        raise LocalStackError("Activation failed")
    print(f"Account {data.email} is active (organization {org}). Sign in at the workspace.")
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"PostgreSQL folder (default {DEFAULT_DIR})")
    sub = ap.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="start PostgreSQL, apply migrations, run the API and the worker")
    run.add_argument("--provider", choices=["groq-free", "anthropic", "none"], default="groq-free")
    run.add_argument("--port", type=int, default=8770)
    run.add_argument("--web-origin", default=WEB_ORIGIN)
    run.add_argument("--keep-running", action="store_true", help="leave PostgreSQL running when the API stops")
    acct = sub.add_parser("create-account", help="create and activate one account (asks for the password)")
    acct.add_argument("--email", required=True)
    acct.add_argument("--name", required=True)
    return ap


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    return cmd_run(args) if args.command == "run" else cmd_create_account(args)


if __name__ == "__main__":
    sys.exit(main())
