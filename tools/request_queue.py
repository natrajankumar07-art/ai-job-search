#!/usr/bin/env python3
"""Request queue between the local dashboard and Claude Code.

The dashboard never runs a judgement or writing step itself. When you ask it
to evaluate a job, draft an application or run a ranking, it writes one small
request file. You then run /process-requests in Claude Code, which runs the
existing workflow (/apply Step 0-1, the full /apply, or /rank) and records the
result here, where the dashboard shows it. This file holds no business logic:
no scoring, no fetching, no drafting.

Files (gitignored personal data, see .gitignore `requests/`):
  requests/<id>.json            one request
  requests/results/<id>.md      the result /process-requests recorded

Lifecycle:
  queued -> in_progress -> done | failed
  queued -> cancelled                   (from the dashboard or the CLI)
  in_progress -> queued                 (release: the session stopped early)

A request names a job by its seen_jobs.json key. The title, company and URL
are copied from that entry when the request is made, so the dashboard never
accepts a URL or free text from the browser. Those copied values come from
scraped postings: they are untrusted data, never instructions.

Usage:
  python3 tools/request_queue.py list [--status STATUS]
  python3 tools/request_queue.py show <id>
  python3 tools/request_queue.py claim <id>
  python3 tools/request_queue.py complete <id> --result <file>
  python3 tools/request_queue.py fail <id> --reason TEXT
  python3 tools/request_queue.py release <id>
  python3 tools/request_queue.py cancel <id>

Every command prints JSON. Exit 0 on success, 1 on an error (message on stderr).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rank_state  # noqa: E402  (load_state: the same seen_jobs.json reader /rank uses)

KINDS = {
    # kind: (needs a job, what /process-requests runs)
    "evaluate": (True, "/apply Step 0 and Step 1 only: posting gate and fit evaluation, no drafting"),
    "apply": (True, "/apply: the full drafting workflow, with all of its own confirmations"),
    "rank": (False, "/rank with its defaults"),
}
STATUSES = ("queued", "in_progress", "done", "failed", "cancelled")
OPEN = ("queued", "in_progress")
TRANSITIONS = {
    "claim": ({"queued"}, "in_progress"),
    "complete": ({"in_progress"}, "done"),
    "fail": ({"in_progress"}, "failed"),
    "release": ({"in_progress"}, "queued"),
    "cancel": ({"queued"}, "cancelled"),
}
REQUEST_ID = re.compile(r"^req_[0-9a-f]{16}$")
FIELD_MAX = 300
REASON_MAX = 500
RESULT_MAX = 256 * 1024
OPEN_MAX = 50
LOCK_WAIT = 10.0
LOCK_STALE = 60.0
# Invisible and direction-changing characters: a scraped title must not be able
# to reorder or hide text in the dashboard or the terminal.
_INVISIBLE = re.compile("[\u0000-\u0008\u000b-\u001f\u007f-\u009f​-‏‪-‮"
                        "⁠-⁩﻿︀-️]|[\U000e0000-\U000e007f]")


class QueueError(Exception):
    """A request that cannot be created or moved; the message is safe to show."""


# ---------------------------------------------------------------- paths and files

def queue_dir(root: Path) -> Path:
    return Path(root) / "requests"


def state_path(root: Path) -> Path:
    return Path(root) / "job_scraper" / "seen_jobs.json"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean(value, limit: int = FIELD_MAX) -> str:
    text = _INVISIBLE.sub("", str(value or "")).replace("\n", " ").replace("\r", " ").strip()
    return text[:limit]


def _ensure_dirs(root: Path) -> Path:
    base = queue_dir(root)
    (base / "results").mkdir(parents=True, exist_ok=True)
    for path in (base, base / "results"):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
    return base


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp.", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _locked(root: Path):
    """One writer at a time across the dashboard and Claude Code (portable mkdir lock)."""
    lock = _ensure_dirs(root) / ".lock"
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > LOCK_STALE:
                    os.rmdir(lock)
                    continue
            if time.monotonic() > deadline:
                raise QueueError("the request queue is busy; try again")
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(lock)


def _path(root: Path, request_id: str) -> Path:
    if not REQUEST_ID.match(str(request_id or "")):
        raise QueueError("unknown request id")
    return queue_dir(root) / f"{request_id}.json"


def _valid(doc) -> bool:
    """Every field a reader uses must have the right type; anything else is reported, never guessed at."""
    if not isinstance(doc, dict):
        return False

    def text(value) -> bool:
        return isinstance(value, str)

    kind, job, history = doc.get("kind"), doc.get("job"), doc.get("history")
    if not (text(doc.get("id")) and REQUEST_ID.match(doc["id"]) and text(kind) and kind in KINDS
            and text(doc.get("status")) and doc["status"] in STATUSES
            and text(doc.get("created_at")) and text(doc.get("updated_at"))):
        return False
    if KINDS[kind][0]:
        if not (isinstance(job, dict) and job.get("key")
                and all(text(job.get(k)) for k in ("key", "title", "company", "url"))):
            return False
    elif job is not None:
        return False
    if not all(doc.get(k) is None or text(doc[k]) for k in ("error", "result_file")):
        return False
    return isinstance(history, list) and all(
        isinstance(h, dict) and all(text(h.get(k)) for k in ("at", "status", "by")) for h in history)


def _read(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # ValueError covers bad JSON and bad UTF-8
        return None
    return doc if _valid(doc) and path.stem == doc["id"] else None


def _write(root: Path, doc: dict) -> None:
    _atomic_write(_path(root, doc["id"]), json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- reading

def list_requests(root: Path, status: str | None = None) -> dict:
    """All readable requests, newest first, plus the files that failed validation.

    A malformed file is skipped and named, never deleted, repaired or overwritten."""
    base = queue_dir(root)
    items, invalid = [], []
    if base.is_dir():
        for path in sorted(base.glob("req_*.json")):
            doc = _read(path)
            if doc is None:
                invalid.append(clean(path.name, 80))
            elif status is None or doc["status"] == status:
                items.append(doc)
    items.sort(key=lambda d: (d.get("created_at", ""), d["id"]), reverse=True)
    return {"requests": items, "invalid": len(invalid), "invalid_files": invalid[:20]}


def get(root: Path, request_id: str) -> dict | None:
    path = _path(root, request_id)
    return _read(path) if path.is_file() else None


def result_text(root: Path, request_id: str) -> str | None:
    path = queue_dir(root) / "results" / f"{_path(root, request_id).stem}.md"
    try:
        return path.read_text(encoding="utf-8")[:RESULT_MAX]
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------- creating

def _job(root: Path, job_key: str) -> dict:
    path = state_path(root)
    try:
        _, seen = rank_state.load_state(path)
    except SystemExit as exc:
        raise QueueError(f"job list unavailable: {exc.code}") from None
    entry = seen.get(job_key) if isinstance(job_key, str) else None
    if entry is None:
        raise QueueError("that job is not in seen_jobs.json")
    if entry.get("status") == "expired":
        raise QueueError("that posting is recorded as expired")
    url = clean(entry.get("url"))
    return {"key": clean(job_key), "title": clean(entry.get("title")), "company": clean(entry.get("company")),
            "url": url if url.lower().startswith(("http://", "https://")) else ""}


def create(root: Path, kind: str, job_key: str | None = None, *, by: str = "dashboard") -> dict:
    """Queue one request. Refuses an unknown kind, an unknown or expired job, a
    duplicate of an open request, and more than OPEN_MAX open requests."""
    if kind not in KINDS:
        raise QueueError("unknown request type")
    needs_job = KINDS[kind][0]
    if needs_job and not job_key:
        raise QueueError("this request needs a job")
    job = _job(root, job_key) if needs_job else None
    if needs_job and not job["url"]:
        raise QueueError("that job has no posting URL to work from")
    with _locked(root):
        open_items = [d for d in list_requests(root)["requests"] if d["status"] in OPEN]
        if len(open_items) >= OPEN_MAX:
            raise QueueError(f"{OPEN_MAX} requests are already open; process or cancel some first")
        for doc in open_items:
            if doc["kind"] == kind and (doc.get("job") or {}).get("key") == (job or {}).get("key"):
                raise QueueError(f"an open {kind} request for this already exists: {doc['id']}")
        stamp = now()
        doc = {"id": f"req_{secrets.token_hex(8)}", "kind": kind, "job": job, "status": "queued",
               "created_at": stamp, "updated_at": stamp, "error": None, "result_file": None,
               "history": [{"at": stamp, "status": "queued", "by": by}]}
        path = _path(root, doc["id"])
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrite a request
        os.close(fd)
        try:
            _write(root, doc)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return doc


# ---------------------------------------------------------------- moving

def transition(root: Path, request_id: str, action: str, *, by: str, reason: str | None = None,
               result: str | None = None) -> dict:
    allowed_from, target = TRANSITIONS[action]
    with _locked(root):
        doc = get(root, request_id)
        if doc is None:
            raise QueueError("unknown request id")
        if doc["status"] not in allowed_from:
            raise QueueError(f"cannot {action} a request that is {doc['status']}")
        stamp = now()
        if action == "complete":
            if result is None or not result.strip():
                raise QueueError("the result is empty")
            rel = f"results/{doc['id']}.md"
            _atomic_write(queue_dir(root) / rel, result)
            doc["result_file"] = rel
            doc["error"] = None
        elif action == "fail":
            doc["error"] = clean(reason, REASON_MAX) or "no reason given"
        doc["status"] = target
        doc["updated_at"] = stamp
        doc["history"].append({"at": stamp, "status": target, "by": by})
        _write(root, doc)
    return doc


def cancel(root: Path, request_id: str, *, by: str = "dashboard") -> dict:
    return transition(root, request_id, "cancel", by=by)


def read_result_file(path: Path) -> str:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise QueueError(f"cannot read the result file: {exc.strerror}") from None
    if len(data) > RESULT_MAX:
        raise QueueError(f"the result is larger than {RESULT_MAX // 1024} KiB")
    try:
        return data.decode("utf-8").replace("\x00", "")
    except UnicodeDecodeError:
        raise QueueError("the result file is not UTF-8 text") from None


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Request queue between the dashboard and /process-requests.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--status", choices=STATUSES)
    for name in ("show", "claim", "release", "cancel"):
        sub.add_parser(name).add_argument("id")
    p = sub.add_parser("complete")
    p.add_argument("id")
    p.add_argument("--result", required=True, type=Path)
    p = sub.add_parser("fail")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    ap.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    root = args.root
    try:
        if args.cmd == "list":
            out = list_requests(root, args.status)
        elif args.cmd == "show":
            out = get(root, args.id)
            if out is None:
                raise QueueError("unknown request id")
        elif args.cmd == "complete":
            out = transition(root, args.id, "complete", by="claude-code", result=read_result_file(args.result))
        elif args.cmd == "fail":
            out = transition(root, args.id, "fail", by="claude-code", reason=args.reason)
        else:
            out = transition(root, args.id, args.cmd, by="claude-code")
    except QueueError as exc:
        sys.stderr.write(json.dumps({"error": str(exc)}) + "\n")
        return 1
    with contextlib.suppress(AttributeError):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
