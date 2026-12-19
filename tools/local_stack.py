"""Run the whole AI Job Search OS stack on this computer: PostgreSQL, the API and the worker.

    python3 tools/local_stack.py run [--provider groq-free|anthropic|none]
    python3 tools/local_stack.py create-account --email you@example.com --name "Your Name"   # second terminal

Then, in b12/local:  npm install && npm run dev   and open http://127.0.0.1:4321

What this is:
- A persistent local PostgreSQL cluster (default ~/.ai-job-search/pg) on a Unix socket only, no TCP port.
  The repository's migrations are applied unchanged, with the same login roles as production.
- The API from backend.api.app.create_app, unchanged, in the development environment, on 127.0.0.1 only,
  with session (password) authentication and one allowed website origin (the local workspace build).
- The worker from backend.app.worker, unchanged, as a child process, with the provider you choose.
  groq-free reads GROQ_API_KEY and GROQ_FREE_PLAN=1 from your environment; anthropic reads ANTHROPIC_API_KEY.
  This script never reads, prints or stores a key.
- Accounts: the API's password registration needs an email provider that does not exist yet, so it stays
  switched off. create-account creates and activates one real account through the same database functions
  the API uses (auth_register_pending, auth_activate) and asks for the password in the terminal.

Nothing here is synthetic and nothing is seeded: the account, the profile, the postings and the evaluations
are whatever you create. Refuses to run with BACKEND_ENV=production.
"""

from __future__ import annotations

import argparse
import getpass
import glob
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_DIR = Path(os.environ.get("AI_JOB_SEARCH_LOCAL_DIR", Path.home() / ".ai-job-search" / "pg"))
PORT, DBNAME = 54330, "jobsearch"
WEB_ORIGIN = "http://127.0.0.1:4321"


def pg_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for pattern in ("/usr/lib/postgresql/*/bin", "/opt/homebrew/opt/postgresql@*/bin", "/opt/homebrew/bin",
                    "/usr/local/opt/postgresql@*/bin", "/Applications/Postgres.app/Contents/Versions/*/bin"):
        for folder in sorted(glob.glob(pattern), reverse=True):
            if os.access(os.path.join(folder, name), os.X_OK):
                return os.path.join(folder, name)
    sys.exit(f"PostgreSQL server program '{name}' not found. Install PostgreSQL 13+ (e.g. brew install postgresql@16).")


class LocalPostgres:
    def __init__(self, folder: Path):
        self.dir, self.data = folder, folder / "data"
        self.env = {**os.environ, "LC_ALL": "C", "LANG": "C"}

    def dsn(self, user: str = "postgres", dbname: str = DBNAME) -> str:
        return f"host={self.dir} port={PORT} dbname={dbname} user={user}"

    def running(self) -> bool:
        return subprocess.run([pg_bin("pg_ctl"), "-D", str(self.data), "status"], env=self.env,
                              capture_output=True).returncode == 0

    def start(self) -> bool:
        """Create the cluster on first use and start it. True if this call started it."""
        if len(str(self.dir)) > 90:
            sys.exit(f"{self.dir} is too long for a Unix socket path; set AI_JOB_SEARCH_LOCAL_DIR to a shorter folder")
        if self.running():
            return False

        def run(command):
            done = subprocess.run(command, env=self.env, capture_output=True, text=True)
            if done.returncode:
                sys.exit(f"{Path(command[0]).name} failed:\n{done.stderr or done.stdout}")
        if not (self.data / "PG_VERSION").exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            run([pg_bin("initdb"), "-D", str(self.data), "-U", "postgres", "--auth=trust", "-E", "UTF8", "--locale=C"])
        # Unix socket in a folder only you can open; no TCP listener at all.
        options = f"-k {self.dir} -c listen_addresses='' -p {PORT} -c lock_timeout=30s"
        run([pg_bin("pg_ctl"), "-D", str(self.data), "-l", str(self.dir / "log"), "-w", "-o", options, "start"])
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
        sys.exit("local_stack is for development only; unset BACKEND_ENV=production")


def cmd_run(args) -> int:
    check_environment()
    import uvicorn  # noqa: PLC0415

    from backend.api.app import create_app  # noqa: PLC0415
    from backend.api.auth import SessionAuthenticator  # noqa: PLC0415
    pg = LocalPostgres(args.dir)
    started = pg.start()
    applied = migrate(pg)
    print(f"PostgreSQL: {pg.dir} (socket only, port {PORT}); migrations applied now: {applied or 'none pending'}")
    env = {**os.environ, "BACKEND_ENV": os.environ["BACKEND_ENV"],
           "APP_DATABASE_URL": pg.dsn(user="jobsearch_app_login"),
           "WORKER_DATABASE_URL": pg.dsn(user="jobsearch_worker_login")}
    env.pop("DATABASE_URL", None)  # the worker must use its own logins, never the superuser
    worker = subprocess.Popen([sys.executable, "-m", "backend.app.worker", "--loop", "--idle", "2",
                               "--provider", args.provider], cwd=ROOT, env=env)
    time.sleep(1.5)
    if worker.poll() is not None:
        print(f"The worker stopped at start (exit {worker.returncode}); see the message above.", file=sys.stderr)
        if started:
            pg.stop()
        return 1
    db = database(pg)
    app = create_app(db, authenticator=SessionAuthenticator(), environment=os.environ["BACKEND_ENV"],
                     password_registration=False, web_origin=args.web_origin,
                     ai_evaluation=args.provider != "none")
    print(f"API: http://127.0.0.1:{args.port}/api/v1  (website origin allowed: {args.web_origin})\n"
          f"Worker: pid {worker.pid}, provider {args.provider}\n"
          f"Workspace: cd b12/local && npm run dev, then open {args.web_origin}\n"
          "Ctrl+C stops the API and worker; the database is kept.", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    except KeyboardInterrupt:
        pass
    finally:
        worker.terminate()
        try:
            worker.wait(10)
        except subprocess.TimeoutExpired:
            worker.kill()
        db.close()
        if started and not args.keep_running:
            pg.stop()
    return 0


def cmd_create_account(args) -> int:
    check_environment()
    from backend.api.auth import hash_password, new_session_token, session_digest  # noqa: PLC0415
    pg = LocalPostgres(args.dir)
    if not pg.running():
        sys.exit("PostgreSQL is not running: start `python3 tools/local_stack.py run` first")
    password = os.environ.get("LOCAL_ACCOUNT_PASSWORD") if args.password_from_env else None
    if not password:
        password = getpass.getpass("Password (12+ characters): ")
        if password != getpass.getpass("Repeat password: "):
            sys.exit("The passwords differ")
    if len(password) < 12:
        sys.exit("Use at least 12 characters")
    db = database(pg)
    try:
        token = new_session_token()
        with db.auth() as cur:
            cur.execute("SELECT auth_register_pending(%s,%s,%s,%s)",
                        (args.email, args.name, hash_password(password), session_digest(token)))
        with db.auth() as cur:
            cur.execute("SELECT auth_activate(%s) AS org", (session_digest(token),))
            org = cur.fetchone()["org"]
    finally:
        db.close()
    if not org:
        sys.exit("Activation failed")
    print(f"Account {args.email} is active (organization {org}). Sign in at the workspace.")
    return 0


def main(argv=None) -> int:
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
    acct.add_argument("--password-from-env", action="store_true",
                      help="read LOCAL_ACCOUNT_PASSWORD instead of asking (for scripted local tests)")
    args = ap.parse_args(argv)
    return cmd_run(args) if args.command == "run" else cmd_create_account(args)


if __name__ == "__main__":
    sys.exit(main())
