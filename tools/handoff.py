#!/usr/bin/env python3
"""Manual submission handoff for an approved application package (phase 4).

Run: python3 tools/handoff.py check <package_id> --version N --out <dir>
     python3 tools/handoff.py attest-open <package_id> --version N --out <dir>   (terminal only)
     python3 tools/handoff.py record-submitted <package_id> --version N [--reference REF]
     python3 tools/handoff.py record-failed <package_id> --version N --reason TEXT
     python3 tools/handoff.py submission-status --company NAME --role ROLE      (read-only)

Nothing here submits an application. `check` confirms, immediately before the
user submits by hand, that:
  1. the package is approved, its files still hash to the approved hash, and the
     stored decision (including the user's own declaration answers) is intact;
  2. the vacancy has no recorded submission and no non-draft tracker row;
  3. the vacancy is re-verified NOW: this tool fetches the official URL itself
     through tools/fetch_page.py (GET only, robots.txt enforced) and stops if the
     page is closed, unreachable, cannot be verified, or materially changed.
Only then does it write handoff.md (0600, outside the repo) with the files to
upload, the official URL, the proposed answers and the user's confirmed
declaration answers. A handoff is valid for 24 hours.

Material change (strict): every significant line of the approved posting must
still appear, word for word after case and punctuation folding, in the live
page text. Extra page content is ignored; any missing or altered posting line
stops the handoff. A page with too little text to compare (for example one
rendered by JavaScript) is "cannot be verified", not "open".

`attest-open` is the user's own fallback for an unverifiable or unreachable
page only (never closed or changed): run in their terminal after viewing the
posting themselves; it records a user-attested verification.

`submission-status` is the read-only lookup /outcome runs before it moves a
tracker row off `drafted`: it reports whether the approval store holds a
package for that company and role and whether a submission was recorded, so
"approved" or "prepared" is never silently recorded as "applied". It opens the
database read-only and never creates it.

Standard library only. Exit 0 on success, 1 with a JSON error on stderr.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import app_package  # noqa: E402
import approval_store as store  # noqa: E402

TRACKER = ROOT / "job_search_tracker.csv"
HANDOFF_HOURS = 24
MIN_PAGE_CHARS = 200
SIGNIFICANT_WORDS = 6
APPLIED_STATUSES = {"applied", "interview", "offer", "hired", "rejected", "no_response", "no response",
                    "offer_declined", "offer declined", "withdrawn"}
CLOSED_PATTERNS = [re.compile(p, re.I) for p in (
    r"no longer accepting applications",
    r"\b(?:this|the)\s+(?:job|position|vacancy|role|posting|opening)\s+(?:is|has\s+been)\s+(?:now\s+)?(?:closed|filled|expired|removed)\b",
    r"\b(?:job|position|vacancy|posting)\s+(?:has\s+)?expired\b",
    r"\bapplications?\s+(?:are|is)\s+(?:now\s+)?closed\b",
    r"\b(?:job|position|vacancy|posting)\s+is\s+no\s+longer\s+available\b",
)]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS handoffs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  package_id TEXT NOT NULL, version INTEGER NOT NULL, at TEXT NOT NULL, expires_at TEXT,
  method TEXT NOT NULL, result TEXT NOT NULL, http_status INTEGER, page_sha256 TEXT, reason TEXT
);
"""


class HandoffError(Exception):
    pass


# ---------------------------------------------------------------- matching

def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


ARCHIVE_META = re.compile(r"^\s*(?:#\s|(?:source|archived|fetched|retrieved)\s*:)", re.I)
GUARD_SECTION = re.compile(r"^\s*##\s*posting_guard\b", re.I)


def strip_archive_header(posting: str) -> str:
    """Drop the lines the workspace adds when it saves a posting, which never appear on the live page.

    Only the leading block counts: blank lines, a `# <title>` heading and `Source:` / `Archived:` /
    `Fetched:` / `Retrieved:` lines before the first line of posting text, plus a trailing
    `## posting_guard` section. Everything from the first posting line on is compared as before.
    """
    lines = posting.splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip() or ARCHIVE_META.match(lines[start])):
        start += 1
    end = next((i for i in range(start, len(lines)) if GUARD_SECTION.match(lines[i])), len(lines))
    return "\n".join(lines[start:end])


def significant_lines(posting: str) -> list[str]:
    lines = [_fold(line) for line in strip_archive_header(posting).splitlines()]
    long = [line for line in lines if len(line.split()) >= SIGNIFICANT_WORDS]
    return long or [line for line in lines if len(line.split()) >= 3]


def compare(posting: str, page_text: str) -> tuple[str, list[str]]:
    """'open' when every significant posting line is in the page, else 'changed' / 'cannot_verify'."""
    if len(page_text.strip()) < MIN_PAGE_CHARS:
        return "cannot_verify", ["the page returned too little text to compare (it may need JavaScript)"]
    for pattern in CLOSED_PATTERNS:
        match = pattern.search(page_text)
        if match:
            return "closed", [f"page says: \"{match.group(0)}\""]
    wanted = significant_lines(posting)
    if not wanted:
        return "cannot_verify", ["the approved posting has no lines long enough to compare"]
    haystack = f" {_fold(page_text)} "
    missing = [line for line in wanted if f" {line} " not in haystack]
    if missing:
        share = len(missing) / len(wanted)
        if share == 1.0:
            return "cannot_verify", ["none of the approved posting text was found on the page"]
        return "changed", [f"{len(missing)} of {len(wanted)} posting lines missing or altered, e.g.: "
                           + "; ".join(m[:90] for m in missing[:3])]
    return "open", []


# ---------------------------------------------------------------- fetching

def fetch(url: str) -> dict:
    """Fetch through tools/fetch_page.py so robots.txt and every network guard apply."""
    tmp = Path(tempfile.mkdtemp(prefix="handoff-"))
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "fetch_page.py"), url, "--out", str(tmp / "page.html"),
             "--text", "--max-chars", "400000"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {"outcome": "unreachable", "http_status": None, "text": "", "detail": "fetch timed out"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if proc.returncode == 1:
        return {"outcome": "cannot_verify", "http_status": None, "text": "",
                "detail": "robots.txt does not permit automated access to this page"}
    status = re.search(r"^HTTP (\d{3}) ", proc.stdout, re.M)
    if proc.returncode != 0 or not status:
        return {"outcome": "unreachable", "http_status": None, "text": "", "detail": "fetch failed"}
    code = int(status.group(1))
    text = proc.stdout.split("--- text ---", 1)[1] if "--- text ---" in proc.stdout else ""
    if code in (404, 410):
        return {"outcome": "closed", "http_status": code, "text": text, "detail": f"HTTP {code}"}
    if code != 200:
        return {"outcome": "unreachable", "http_status": code, "text": text, "detail": f"HTTP {code}"}
    return {"outcome": "fetched", "http_status": code, "text": text, "detail": ""}


# ---------------------------------------------------------------- checks

def _conn_ready(conn) -> None:
    conn.executescript(SCHEMA_SQL)


def _approved_decision(conn, row) -> dict:
    tok = conn.execute(
        "SELECT * FROM approvals WHERE package_id=? AND version=? AND decision='approved' ORDER BY id DESC LIMIT 1",
        (row["package_id"], row["version"])).fetchone()
    if tok is None:
        raise HandoffError("no recorded approval for this package version")
    answers = json.loads(tok["declaration_answers"] or "{}")
    expected = store.hashlib.sha256(app_package.canonical_json(
        {"package_hash": row["package_hash"], "declaration_answers": answers})).hexdigest()
    if tok["package_hash"] != row["package_hash"] or not store.hmac.compare_digest(expected, tok["decision_hash"] or ""):
        raise HandoffError("the stored approval does not match this package (decision hash mismatch)")
    return answers


def _tracker_conflict(tracker: Path, company: str, role: str) -> str | None:
    if not tracker.exists():
        return None
    key = (_fold(company), _fold(role))
    with open(tracker, encoding="utf-8", newline="") as handle:
        for rec in csv.DictReader(handle):
            if (_fold(rec.get("company") or ""), _fold(rec.get("role") or "")) == key:
                status = (rec.get("status") or "").strip().lower()
                if status in APPLIED_STATUSES:
                    return f"job_search_tracker.csv already has this application with status '{status}'"
    return None


def preflight(conn, package_id: str, version: int, tracker: Path, now=None):
    _conn_ready(conn)
    store.sweep_expired(conn, now)
    row = store._package(conn, package_id, version)
    if row["status"] not in ("approved", "handed_off"):
        raise HandoffError(f"package is '{row['status']}'; only an approved package can be handed off")
    if not store.recheck(conn, package_id, version, now)["ok"]:
        raise HandoffError("package files changed after approval; the approval is invalidated")
    answers = _approved_decision(conn, row)
    if conn.execute("SELECT 1 FROM submissions WHERE vacancy_key=? AND status='submitted'", (row["vacancy_key"],)).fetchone():
        raise HandoffError("an application for this vacancy is already recorded as submitted")
    conflict = _tracker_conflict(tracker, row["company"], row["role"])
    if conflict:
        raise HandoffError(conflict + "; refusing a duplicate application")
    return row, answers


def _record(conn, row, method, result, http_status=None, page_sha=None, reason=None, now=None):
    moment = store._now(now)
    expires = store._iso(moment + timedelta(hours=HANDOFF_HOURS)) if result == "open" else None
    conn.execute(
        "INSERT INTO handoffs (package_id, version, at, expires_at, method, result, http_status, page_sha256, reason) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (row["package_id"], row["version"], store._iso(moment), expires, method, result, http_status, page_sha, reason))
    return expires


def _safe_out(out: Path) -> Path:
    out = Path(out).resolve()
    if out == ROOT or ROOT in out.parents:
        raise HandoffError("--out must be outside the repository (use the session scratchpad)")
    return out


def _write_handoff(out: Path, row, answers: dict, expires: str, method: str) -> Path:
    out = _safe_out(out)
    out.mkdir(parents=True, exist_ok=True)
    base = Path(row["path"])
    proposed = json.loads((base / "answers.json").read_text(encoding="utf-8"))["answers"]
    declarations = json.loads((base / "declarations.json").read_text(encoding="utf-8"))["declarations"]
    lines = [
        f"# Handoff: {row['company']} - {row['role']}",
        "",
        f"- Package: {row['package_id']} v{row['version']} (SHA-256 {row['package_hash']})",
        f"- Vacancy verified: {method}; this handoff expires {expires}. After that, run the check again.",
        f"- Apply only through the official URL: {row['vacancy_url']}",
        "",
        "## Upload exactly these files",
        f"- CV: {base / 'cv.pdf'}",
        f"- Cover letter: {base / 'cover_letter.pdf'}",
        "",
        "## Approved answers",
    ]
    lines += [f"- **{a['question']}**\n  {a['answer']}" for a in proposed] or ["- None"]
    lines += ["", "## Your confirmed declaration answers (from your approval)"]
    lines += [f"- **{d['question']}**\n  {answers.get(d['id'], '(missing - stop)')}" for d in declarations] or ["- None"]
    lines += ["", "## Stop instead of improvising",
              "- If the form asks anything not covered above, or a sensitive question (visa, salary, criminal record,",
              "  consent, diversity) differs from what you approved, stop and re-package for a new approval.",
              "- Stop at any CAPTCHA you cannot complete, any error, or anything you are unsure of.",
              "- Afterwards tell Claude the result: record-submitted (with the reference number, if any) or record-failed."]
    path = out / f"handoff-{row['package_id']}-v{row['version']}.md"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def check(conn, package_id: str, version: int, out: Path, tracker: Path = TRACKER, fetcher=fetch, now=None) -> dict:
    _safe_out(out)
    row, answers = preflight(conn, package_id, version, tracker, now)
    posting = (Path(row["path"]) / "posting.md").read_text(encoding="utf-8")
    page = fetcher(row["vacancy_url"])
    if page["outcome"] == "fetched":
        result, reasons = compare(posting, page["text"])
    else:
        result, reasons = page["outcome"], [page["detail"]]
    page_sha = app_package.sha256_bytes(page["text"].encode("utf-8")) if page.get("text") else None
    reason = "; ".join(r for r in reasons if r) or None
    expires = _record(conn, row, "automated_fetch", result, page.get("http_status"), page_sha, reason, now)
    if result != "open":
        if row["status"] == "handed_off":
            store._set_status(conn, package_id, version, "approved", now)
        store.audit(conn, "handoff_stopped", package_id, version, now, result=result, reason=reason,
                    http_status=page.get("http_status"))
        raise HandoffError(f"vacancy check stopped the handoff: {result}" + (f" ({reason})" if reason else ""))
    path = _write_handoff(out, row, answers, expires, "automated fetch of the official URL")
    store._set_status(conn, package_id, version, "handed_off", now)
    store.audit(conn, "handoff_ready", package_id, version, now, method="automated_fetch", expires_at=expires,
                http_status=page.get("http_status"), page_sha256=page_sha)
    return {"package_id": package_id, "version": version, "result": "open", "status": "handed_off",
            "expires_at": expires, "handoff_file": str(path), "submitted": False}


def attest_open(conn, package_id: str, version: int, out: Path, tracker: Path = TRACKER, now=None,
                confirm=None) -> dict:
    _safe_out(out)
    row, answers = preflight(conn, package_id, version, tracker, now)
    last = conn.execute("SELECT result FROM handoffs WHERE package_id=? AND version=? ORDER BY id DESC LIMIT 1",
                        (package_id, version)).fetchone()
    if last is None or last["result"] not in ("cannot_verify", "unreachable"):
        raise HandoffError("attest-open is only for a page the automated check could not verify or reach; "
                           "run check first (a closed or changed vacancy cannot be attested)")
    if confirm is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise HandoffError("attest-open runs only in an interactive terminal, typed by you")
        print(f"{row['company']} - {row['role']}\nOfficial URL: {row['vacancy_url']}")
        confirm = input('Open the URL yourself now. If the posting is open and unchanged, type "attest": ').strip().lower()
    if confirm != "attest":
        raise HandoffError("not attested; nothing changed")
    expires = _record(conn, row, "user_attested", "open", reason="user viewed the posting and attested it open and unchanged", now=now)
    path = _write_handoff(out, row, answers, expires, "attested by you after viewing the posting")
    store._set_status(conn, package_id, version, "handed_off", now)
    store.audit(conn, "handoff_ready", package_id, version, now, method="user_attested", expires_at=expires)
    return {"package_id": package_id, "version": version, "result": "open", "status": "handed_off",
            "expires_at": expires, "handoff_file": str(path), "submitted": False}


def _handed_off(conn, package_id: str, version: int):
    _conn_ready(conn)
    row = store._package(conn, package_id, version)
    if row["status"] != "handed_off":
        raise HandoffError(f"package is '{row['status']}', not handed off")
    last = conn.execute("SELECT * FROM handoffs WHERE package_id=? AND version=? AND result='open' ORDER BY id DESC LIMIT 1",
                        (package_id, version)).fetchone()
    return row, last


def record_submitted(conn, package_id: str, version: int, reference: str = "", now=None) -> dict:
    row, last = _handed_off(conn, package_id, version)
    moment = store._now(now)
    late = bool(last and last["expires_at"] and store._iso(moment) > last["expires_at"])
    reference = re.sub(r"[\x00-\x1f\x7f]", "", reference or "").strip()[:200] or None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO submissions (package_id, version, vacancy_key, channel, status, at, reference) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (package_id, version, row["vacancy_key"], "manual", "submitted", store._iso(moment), reference))
        store._set_status(conn, package_id, version, "submitted", now)
        store.audit(conn, "submitted", package_id, version, now, channel="manual", reference=reference,
                    recorded_after_handoff_expiry=late)
        conn.execute("COMMIT")
    except store.sqlite3.IntegrityError:
        conn.execute("ROLLBACK")
        raise HandoffError("an application for this vacancy is already recorded as submitted") from None
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"package_id": package_id, "version": version, "status": "submitted", "at": store._iso(moment),
            "reference": reference, "recorded_after_handoff_expiry": late}


def record_failed(conn, package_id: str, version: int, reason: str, now=None) -> dict:
    row, _ = _handed_off(conn, package_id, version)
    reason = re.sub(r"[\x00-\x1f\x7f]", " ", reason or "").strip()[:500]
    if not reason:
        raise HandoffError("--reason is required")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO submissions (package_id, version, vacancy_key, channel, status, at, error) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (package_id, version, row["vacancy_key"], "manual", "failed", store._iso(store._now(now)), reason))
        # The approval stands; a retry needs a fresh vacancy check.
        store._set_status(conn, package_id, version, "approved", now)
        store.audit(conn, "submission_failed", package_id, version, now, channel="manual", reason=reason)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"package_id": package_id, "version": version, "status": "approved", "submission": "failed", "reason": reason}


def submission_status(db: Path, company: str, role: str) -> dict:
    """Read-only: the vacancy's latest package and any recorded submission.

    state is "no_package" (no database, or no package for this company and
    role: the application was made outside the approval workflow),
    "submitted" (a submission is recorded through /handoff), or
    "not_submitted" (a package exists but nothing records a submission).
    """
    key = (_fold(company or ""), _fold(role or ""))
    if not key[0] or not key[1]:
        raise HandoffError("--company and --role are required")
    db = Path(db)
    if not db.exists():
        return {"state": "no_package", "company": company, "role": role}
    conn = store.sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = store.sqlite3.Row
    try:
        rows = [r for r in conn.execute("SELECT * FROM packages ORDER BY created_at, version")
                if (_fold(r["company"]), _fold(r["role"])) == key]
        if not rows:
            return {"state": "no_package", "company": company, "role": role}
        latest = rows[-1]
        sub = conn.execute(
            "SELECT * FROM submissions WHERE vacancy_key IN (%s) AND status='submitted' ORDER BY id DESC LIMIT 1"
            % ",".join("?" * len({r["vacancy_key"] for r in rows})),
            tuple({r["vacancy_key"] for r in rows})).fetchone()
    finally:
        conn.close()
    out = {"company": latest["company"], "role": latest["role"], "package_id": latest["package_id"],
           "version": latest["version"], "package_status": latest["status"]}
    if sub is not None:
        out.update(state="submitted", package_id=sub["package_id"], version=sub["version"],
                   submitted_at=sub["at"], reference=sub["reference"])
    else:
        out["state"] = "not_submitted"
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--tracker", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "attest-open", "record-submitted", "record-failed"):
        p = sub.add_parser(name)
        p.add_argument("package_id")
        p.add_argument("--version", type=int, required=True)
        if name in ("check", "attest-open"):
            p.add_argument("--out", required=True)
        if name == "record-submitted":
            p.add_argument("--reference", default="")
        if name == "record-failed":
            p.add_argument("--reason", required=True)
    status = sub.add_parser("submission-status")
    status.add_argument("--company", required=True)
    status.add_argument("--role", required=True)
    args = parser.parse_args(argv)
    if args.command == "submission-status":
        try:
            out = submission_status(Path(args.db) if args.db else store.DEFAULT_DB, args.company, args.role)
        except (HandoffError, store.sqlite3.Error) as exc:
            sys.stderr.write(json.dumps({"error": str(exc), "code": "HANDOFF_ERROR"}, ensure_ascii=True) + "\n")
            return 1
        print(json.dumps(out, ensure_ascii=True, indent=2))
        return 0
    tracker = Path(args.tracker) if args.tracker else TRACKER
    conn = store.connect(Path(args.db) if args.db else None)
    try:
        if args.command == "check":
            out = check(conn, args.package_id, args.version, Path(args.out), tracker)
        elif args.command == "attest-open":
            out = attest_open(conn, args.package_id, args.version, Path(args.out), tracker)
        elif args.command == "record-submitted":
            out = record_submitted(conn, args.package_id, args.version, args.reference)
        else:
            out = record_failed(conn, args.package_id, args.version, args.reason)
        print(json.dumps(out, ensure_ascii=True, indent=2))
        return 0
    except (HandoffError, store.ApprovalError) as exc:
        sys.stderr.write(json.dumps({"error": str(exc), "code": "HANDOFF_ERROR"}, ensure_ascii=True) + "\n")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
