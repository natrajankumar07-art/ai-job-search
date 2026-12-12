#!/usr/bin/env python3
"""Local approval store for application packages: tokens, decisions, audit log.

Run: python3 tools/approval_store.py <command> ...
  register <package_dir>              record a built package (supersedes older versions)
  issue <package_id> --version N      new single-use approval code, written to a 0600
                                      file under approvals/outbox/ (never printed)
  approve <package_id> --version N    INTERACTIVE ONLY: refuses without a terminal
  reject <package_id> --version N [--reason TEXT]
  verify <package_id> --version N     re-hash the package; invalidate on mismatch
  status [<package_id>]               list packages (never shows codes)
  verify-chain                        check the audit hash chain
  backup [--dest DIR] [--keep N]      consistent snapshot + checksum, outside the repo
  restore <backup.db>                 checksum + chain verified before replacing

Security model (see tools/README_APPROVALS.md):
- A code is secrets.token_urlsafe(32): 256 random bits. Only an HMAC verifier
  keyed by the code over (package_id, version, package hash) is stored, so a
  code is bound to that exact package version and is useless for any other.
  Codes are single-use, expire (default 7 days), and are never written to the
  database, the audit log, stdout or error messages.
- `approve` reads the code from a hidden terminal prompt and refuses to run
  without a terminal. An agent's shell tool has none, so an agent cannot
  approve on the user's behalf even if it could read the review email.
- Local approval proves possession of the emailed code on this machine
  account. It is only as strong as the user's mailbox and local account.
- The audit log is hash-chained: tamper-EVIDENT, not tamper-proof. Anyone who
  can write the file can rewrite the whole chain; verify-chain detects edits,
  deletions and reordering of rows that were not followed by a full rewrite,
  and off-machine backups are what make a rewrite detectable.

Standard library only. Exit 0 on success, 1 with a JSON error on stderr.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import app_package  # noqa: E402

DEFAULT_DB = ROOT / "approvals" / "approvals.db"
DEFAULT_BACKUP_DIR = Path.home() / "Backups" / "ai-job-search" / "approvals"
DEFAULT_TTL_DAYS = 7
DEFAULT_KEEP = 30
MAX_FAILED_ATTEMPTS = 5
GENESIS = "0" * 64

# Package states. Active ones can still move toward submission.
ACTIVE = ("prepared", "pending_approval", "approval_expired", "approved", "handed_off")
TERMINAL = ("rejected", "invalidated", "superseded", "submitted", "submission_failed")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS packages (
  package_id TEXT NOT NULL, version INTEGER NOT NULL,
  company TEXT NOT NULL, role TEXT NOT NULL, vacancy_key TEXT NOT NULL, vacancy_url TEXT NOT NULL,
  package_hash TEXT NOT NULL, posting_fingerprint TEXT NOT NULL, path TEXT NOT NULL,
  status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (package_id, version)
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  package_id TEXT NOT NULL, version INTEGER NOT NULL, package_hash TEXT NOT NULL,
  verifier TEXT NOT NULL, issued_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  used_at TEXT, revoked_at TEXT, failed_attempts INTEGER NOT NULL DEFAULT 0,
  decision TEXT, decision_hash TEXT, declaration_answers TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS submissions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  package_id TEXT NOT NULL, version INTEGER NOT NULL, vacancy_key TEXT NOT NULL,
  channel TEXT NOT NULL, status TEXT NOT NULL, at TEXT NOT NULL, reference TEXT, error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_submission_per_vacancy
  ON submissions(vacancy_key) WHERE status = 'submitted';
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL,
  package_id TEXT, version INTEGER, details TEXT NOT NULL,
  prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL
);
"""


class ApprovalError(Exception):
    """A refused operation. Messages never contain a code."""


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).replace(microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def connect(db: Path | None = None) -> sqlite3.Connection:
    db = Path(db or DEFAULT_DB)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    try:
        os.chmod(db, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return conn


# ---------------------------------------------------------------- audit chain

def _row_hash(seq: int, at: str, event: str, package_id, version, details: str, prev_hash: str) -> str:
    payload = app_package.canonical_json({
        "seq": seq, "at": at, "event": event, "package_id": package_id,
        "version": version, "details": details, "prev_hash": prev_hash,
    })
    return hashlib.sha256(payload).hexdigest()


def audit(conn: sqlite3.Connection, event: str, package_id=None, version=None, now=None, **details) -> None:
    """Append one audit row. Callers must never pass a code in details."""
    last = conn.execute("SELECT seq, row_hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    seq = (last["seq"] + 1) if last else 1
    prev = last["row_hash"] if last else GENESIS
    at = _iso(_now(now))
    blob = json.dumps(details, sort_keys=True, ensure_ascii=True)
    conn.execute(
        "INSERT INTO audit (seq, at, event, package_id, version, details, prev_hash, row_hash) VALUES (?,?,?,?,?,?,?,?)",
        (seq, at, event, package_id, version, blob, prev, _row_hash(seq, at, event, package_id, version, blob, prev)),
    )


def verify_chain(conn: sqlite3.Connection) -> dict:
    prev, expected_seq = GENESIS, 1
    rows = conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
    for row in rows:
        if row["seq"] != expected_seq:
            return {"ok": False, "rows": len(rows), "broken_at": row["seq"], "reason": f"sequence gap before row {row['seq']}"}
        if row["prev_hash"] != prev:
            return {"ok": False, "rows": len(rows), "broken_at": row["seq"], "reason": "prev_hash does not match the previous row"}
        recomputed = _row_hash(row["seq"], row["at"], row["event"], row["package_id"], row["version"], row["details"], row["prev_hash"])
        if not hmac.compare_digest(recomputed, row["row_hash"]):
            return {"ok": False, "rows": len(rows), "broken_at": row["seq"], "reason": "row content changed"}
        prev, expected_seq = row["row_hash"], expected_seq + 1
    return {"ok": True, "rows": len(rows), "broken_at": None, "reason": None, "head": prev}


# ---------------------------------------------------------------- packages

def _package(conn, package_id: str, version: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM packages WHERE package_id=? AND version=?", (package_id, version)).fetchone()
    if row is None:
        raise ApprovalError(f"no package {package_id} v{version}")
    return row


def _set_status(conn, package_id, version, status, now=None) -> None:
    conn.execute("UPDATE packages SET status=?, updated_at=? WHERE package_id=? AND version=?",
                 (status, _iso(_now(now)), package_id, version))


def _revoke_tokens(conn, package_id, version, now=None) -> int:
    cur = conn.execute(
        "UPDATE approvals SET revoked_at=? WHERE package_id=? AND version=? AND used_at IS NULL AND revoked_at IS NULL",
        (_iso(_now(now)), package_id, version))
    return cur.rowcount


def _invalidate(conn, row, reason: str, now=None) -> None:
    _revoke_tokens(conn, row["package_id"], row["version"], now)
    _set_status(conn, row["package_id"], row["version"], "invalidated", now)
    audit(conn, "invalidated", row["package_id"], row["version"], now, reason=reason)


def register(conn, package_dir: Path, now=None) -> dict:
    result = app_package.verify(Path(package_dir))
    if not result["ok"]:
        raise ApprovalError("package failed verification: " + "; ".join(result["problems"]))
    m = result["manifest"]
    if conn.execute("SELECT 1 FROM submissions WHERE vacancy_key=? AND status='submitted'", (m["vacancy_key"],)).fetchone():
        raise ApprovalError("an application for this vacancy was already submitted; refusing a duplicate package")
    if conn.execute("SELECT 1 FROM packages WHERE package_id=? AND version=?", (m["package_id"], m["version"])).fetchone():
        raise ApprovalError(f"{m['package_id']} v{m['version']} is already registered")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for old in conn.execute(
            f"SELECT * FROM packages WHERE vacancy_key=? AND status IN ({','.join('?' * len(ACTIVE))})",
            (m["vacancy_key"], *ACTIVE)).fetchall():
            _revoke_tokens(conn, old["package_id"], old["version"], now)
            _set_status(conn, old["package_id"], old["version"], "superseded", now)
            audit(conn, "invalidated", old["package_id"], old["version"], now,
                  reason=f"superseded by v{m['version']}", previous_status=old["status"])
        stamp = _iso(_now(now))
        conn.execute(
            "INSERT INTO packages VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["package_id"], m["version"], m["company"], m["role"], m["vacancy_key"], m["vacancy_url"],
             result["package_hash"], m["posting_fingerprint"], str(Path(package_dir).resolve()), "prepared", stamp, stamp))
        audit(conn, "prepared", m["package_id"], m["version"], now, package_hash=result["package_hash"],
              company=m["company"], role=m["role"], vacancy_url=m["vacancy_url"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"package_id": m["package_id"], "version": m["version"], "package_hash": result["package_hash"], "status": "prepared"}


def recheck(conn, package_id: str, version: int, now=None) -> dict:
    """Re-hash from disk; a mismatch invalidates an active package."""
    row = _package(conn, package_id, version)
    result = app_package.verify(Path(row["path"]))
    ok = result["ok"] and hmac.compare_digest(result["package_hash"] or "", row["package_hash"])
    if not ok and row["status"] in ACTIVE:
        _invalidate(conn, row, "package content changed: " + ("; ".join(result["problems"]) or "hash mismatch"), now)
    return {"ok": ok, "status": _package(conn, package_id, version)["status"], "problems": result["problems"]}


# ---------------------------------------------------------------- tokens

def _verifier(code: str, package_id: str, version: int, package_hash: str) -> str:
    message = app_package.canonical_json({"package_id": package_id, "version": version, "package_hash": package_hash})
    return hmac.new(code.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sweep_expired(conn, now=None) -> int:
    moment = _iso(_now(now))
    expired = conn.execute(
        "SELECT * FROM approvals WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at <= ?", (moment,)).fetchall()
    for tok in expired:
        conn.execute("UPDATE approvals SET revoked_at=? WHERE id=?", (moment, tok["id"]))
        row = _package(conn, tok["package_id"], tok["version"])
        if row["status"] == "pending_approval":
            _set_status(conn, tok["package_id"], tok["version"], "approval_expired", now)
        audit(conn, "expired", tok["package_id"], tok["version"], now, token_id=tok["id"])
    return len(expired)


def issue(conn, package_id: str, version: int, ttl_days: int = DEFAULT_TTL_DAYS, outbox: Path | None = None, now=None) -> dict:
    """Create a code, store only its verifier, write the code to a 0600 outbox file."""
    if not 1 <= ttl_days <= 30:
        raise ApprovalError("ttl must be between 1 and 30 days")
    sweep_expired(conn, now)
    row = _package(conn, package_id, version)
    if row["status"] not in ("prepared", "pending_approval", "approval_expired"):
        raise ApprovalError(f"cannot issue a code for a package in status '{row['status']}'")
    if not recheck(conn, package_id, version, now)["ok"]:
        raise ApprovalError("package content changed since it was registered; it is now invalidated")
    code = secrets.token_urlsafe(32)
    moment = _now(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _revoke_tokens(conn, package_id, version, now)
        cur = conn.execute(
            "INSERT INTO approvals (package_id, version, package_hash, verifier, issued_at, expires_at) VALUES (?,?,?,?,?,?)",
            (package_id, version, row["package_hash"], _verifier(code, package_id, version, row["package_hash"]),
             _iso(moment), _iso(moment + timedelta(days=ttl_days))))
        _set_status(conn, package_id, version, "pending_approval", now)
        audit(conn, "token_issued", package_id, version, now, token_id=cur.lastrowid,
              expires_at=_iso(moment + timedelta(days=ttl_days)))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    outbox = Path(outbox or DEFAULT_DB.parent / "outbox")
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{package_id}-v{version}.code"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(code + "\n")
    return {"package_id": package_id, "version": version, "expires_at": _iso(moment + timedelta(days=ttl_days)), "code_file": str(path)}


def _pending_input(row) -> tuple[list, list]:
    base = Path(row["path"])
    answers = json.loads((base / "answers.json").read_text(encoding="utf-8"))["answers"]
    declarations = json.loads((base / "declarations.json").read_text(encoding="utf-8"))["declarations"]
    return [a for a in answers if a["status"] == "needs_input"], declarations


def approve(conn, package_id: str, version: int, code: str, declaration_answers: dict, now=None) -> dict:
    """Library entry point. The CLI wraps it with the terminal-only prompt."""
    sweep_expired(conn, now)
    row = _package(conn, package_id, version)
    if row["status"] != "pending_approval":
        raise ApprovalError(f"package is '{row['status']}', not pending approval")
    if not recheck(conn, package_id, version, now)["ok"]:
        raise ApprovalError("package content changed since the code was issued; approval invalidated, rebuild and re-review")
    tok = conn.execute(
        "SELECT * FROM approvals WHERE package_id=? AND version=? AND used_at IS NULL AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
        (package_id, version)).fetchone()
    if tok is None:
        raise ApprovalError("no active approval code for this package; issue a new one")
    presented = _verifier(code.strip(), package_id, version, row["package_hash"])
    if not (hmac.compare_digest(presented, tok["verifier"]) and hmac.compare_digest(tok["package_hash"], row["package_hash"])):
        failed = tok["failed_attempts"] + 1
        conn.execute("UPDATE approvals SET failed_attempts=? WHERE id=?", (failed, tok["id"]))
        if failed >= MAX_FAILED_ATTEMPTS:
            conn.execute("UPDATE approvals SET revoked_at=? WHERE id=?", (_iso(_now(now)), tok["id"]))
            audit(conn, "token_revoked", package_id, version, now, token_id=tok["id"], reason="too many failed attempts")
        audit(conn, "approval_failed", package_id, version, now, token_id=tok["id"], failed_attempts=failed)
        raise ApprovalError("approval code does not match this package version")
    missing_answers, declarations = _pending_input(row)
    if missing_answers:
        raise ApprovalError("package has answers marked needs_input (" + ", ".join(a["id"] for a in missing_answers)
                            + "); rebuild the package with them filled in")
    final_answers = {}
    for item in declarations:
        answer = declaration_answers.get(item["id"]) if isinstance(declaration_answers, dict) else None
        if not isinstance(answer, str) or not answer.strip():
            raise ApprovalError(f"declaration '{item['id']}' needs your own answer before approval")
        final_answers[item["id"]] = answer.strip()
    decision_hash = hashlib.sha256(app_package.canonical_json(
        {"package_hash": row["package_hash"], "declaration_answers": final_answers})).hexdigest()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE approvals SET used_at=?, decision='approved', decision_hash=?, declaration_answers=? WHERE id=?",
            (_iso(_now(now)), decision_hash, json.dumps(final_answers, sort_keys=True, ensure_ascii=True), tok["id"]))
        _set_status(conn, package_id, version, "approved", now)
        audit(conn, "approved", package_id, version, now, token_id=tok["id"], package_hash=row["package_hash"],
              decision_hash=decision_hash, declarations_confirmed=sorted(final_answers))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"package_id": package_id, "version": version, "status": "approved", "decision_hash": decision_hash}


def reject(conn, package_id: str, version: int, reason: str = "", now=None) -> dict:
    row = _package(conn, package_id, version)
    if row["status"] not in ACTIVE:
        raise ApprovalError(f"package is already '{row['status']}'")
    conn.execute("BEGIN IMMEDIATE")
    try:
        _revoke_tokens(conn, package_id, version, now)
        _set_status(conn, package_id, version, "rejected", now)
        audit(conn, "rejected", package_id, version, now, reason=reason.strip()[:500])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"package_id": package_id, "version": version, "status": "rejected"}


def status(conn, package_id: str | None = None, now=None) -> list[dict]:
    sweep_expired(conn, now)
    query = "SELECT package_id, version, company, role, status, package_hash, updated_at FROM packages"
    rows = conn.execute(query + (" WHERE package_id=?" if package_id else "") + " ORDER BY updated_at DESC",
                        (package_id,) if package_id else ()).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- backup / restore

def _file_sha256(path: Path) -> str:
    return app_package.sha256_file(path)


def backup(conn, dest: Path | None = None, keep: int = DEFAULT_KEEP, now=None) -> dict:
    dest = Path(dest or DEFAULT_BACKUP_DIR)
    if ROOT in dest.resolve().parents or dest.resolve() == ROOT:
        raise ApprovalError("backups must live outside the repository")
    chain = verify_chain(conn)
    if not chain["ok"]:
        raise ApprovalError(f"refusing to back up a broken audit chain (row {chain['broken_at']}: {chain['reason']})")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"approvals-{_now(now).strftime('%Y%m%dT%H%M%SZ')}.db"
    snapshot = sqlite3.connect(str(target))
    try:
        conn.backup(snapshot)
    finally:
        snapshot.close()
    digest = _file_sha256(target)
    (dest / (target.name + ".sha256")).write_text(f"{digest}  {target.name}\n", encoding="ascii")
    for path in (target, dest / (target.name + ".sha256")):
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    snapshots = sorted(dest.glob("approvals-*.db"))
    for old in snapshots[:-keep] if keep > 0 else []:
        old.unlink()
        sidecar = dest / (old.name + ".sha256")
        if sidecar.exists():
            sidecar.unlink()
    audit(conn, "backup", now=now, file=target.name, sha256=digest, audit_rows=chain["rows"])
    return {"file": str(target), "sha256": digest, "audit_rows": chain["rows"]}


def restore(backup_file: Path, db: Path | None = None, now=None) -> dict:
    backup_file, db = Path(backup_file), Path(db or DEFAULT_DB)
    sidecar = backup_file.with_name(backup_file.name + ".sha256")
    try:
        expected = sidecar.read_text(encoding="ascii").split()[0]
    except (OSError, IndexError, UnicodeDecodeError):
        raise ApprovalError("backup checksum file missing or unreadable") from None
    if not hmac.compare_digest(_file_sha256(backup_file), expected):
        raise ApprovalError("backup checksum does not match; refusing to restore")
    probe = sqlite3.connect(str(backup_file))
    probe.row_factory = sqlite3.Row
    try:
        chain = verify_chain(probe)
    finally:
        probe.close()
    if not chain["ok"]:
        raise ApprovalError(f"backup audit chain is broken at row {chain['broken_at']}; refusing to restore")
    kept = None
    if db.exists():
        kept = db.with_name(db.name + f".pre-restore-{_now(now).strftime('%Y%m%dT%H%M%SZ')}")
        shutil.copy2(db, kept)
    db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_file, db)
    conn = connect(db)
    try:
        audit(conn, "restored", now=now, file=backup_file.name, sha256=expected, previous_copy=kept.name if kept else None)
    finally:
        conn.close()
    return {"restored": str(db), "from": str(backup_file), "previous_copy": str(kept) if kept else None}


# ---------------------------------------------------------------- CLI

def _interactive_approve(conn, package_id: str, version: int) -> dict:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ApprovalError(
            "approve runs only in an interactive terminal, typed by you; it cannot be run by an agent or a script"
        )
    row = _package(conn, package_id, version)
    print(f"Approving: {row['company']} - {row['role']}  ({package_id} v{version})")
    print(f"Vacancy:   {row['vacancy_url']}")
    print(f"Package hash (SHA-256): {row['package_hash']}")
    code = getpass.getpass("Approval code from the review email (hidden): ")
    _, declarations = _pending_input(row)
    answers = {}
    for item in declarations:
        print(f"\nDeclaration [{item['category']}]: {item['question']}")
        if item.get("proposed_answer"):
            print(f"Proposed (not final): {item['proposed_answer']}")
        answers[item["id"]] = input("Your answer (required): ")
    if input('\nType "approve" to approve this exact package version: ').strip().lower() != "approve":
        raise ApprovalError("not approved; nothing changed")
    return approve(conn, package_id, version, code, answers)


def _error(message: str) -> int:
    sys.stderr.write(json.dumps({"error": message, "code": "APPROVAL_ERROR"}, ensure_ascii=True) + "\n")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("register").add_argument("package_dir")
    for name in ("issue", "approve", "reject", "verify"):
        p = sub.add_parser(name)
        p.add_argument("package_id")
        p.add_argument("--version", type=int, required=True)
        if name == "issue":
            p.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS)
        if name == "reject":
            p.add_argument("--reason", default="")
    sub.add_parser("status").add_argument("package_id", nargs="?")
    sub.add_parser("verify-chain")
    b = sub.add_parser("backup")
    b.add_argument("--dest", default=None)
    b.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    sub.add_parser("restore").add_argument("backup_file")
    args = parser.parse_args(argv)

    if args.command == "restore":
        try:
            print(json.dumps(restore(Path(args.backup_file), Path(args.db) if args.db else None), ensure_ascii=True))
            return 0
        except ApprovalError as exc:
            return _error(str(exc))

    conn = connect(Path(args.db) if args.db else None)
    try:
        if args.command == "register":
            out = register(conn, Path(args.package_dir))
        elif args.command == "issue":
            outbox = Path(args.db).parent / "outbox" if args.db else None
            out = issue(conn, args.package_id, args.version, args.ttl_days, outbox=outbox)
        elif args.command == "approve":
            out = _interactive_approve(conn, args.package_id, args.version)
        elif args.command == "reject":
            out = reject(conn, args.package_id, args.version, args.reason)
        elif args.command == "verify":
            out = recheck(conn, args.package_id, args.version)
        elif args.command == "status":
            out = status(conn, args.package_id)
        elif args.command == "verify-chain":
            out = verify_chain(conn)
        else:
            out = backup(conn, Path(args.dest) if args.dest else None, args.keep)
        print(json.dumps(out, ensure_ascii=True, indent=2))
        ok = out.get("ok", True) if isinstance(out, dict) else True
        return 0 if ok else 1
    except ApprovalError as exc:
        return _error(str(exc))
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
