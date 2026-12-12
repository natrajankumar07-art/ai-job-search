#!/usr/bin/env python3
"""Render the review email for a registered application package (dry run only).

Run: python3 tools/review_email.py render <package_id> --version N --out <dir> [--to ADDRESS]
     python3 tools/review_email.py prepare-draft <package_id> --version N --out <dir> [--to ADDRESS]
     python3 tools/review_email.py record-draft <package_id> --version N --draft-id ID

Writes review.html, review.txt and review.eml (MIME, PDFs attached) to --out,
which must be outside this repository (the session scratchpad). Nothing is
sent: this tool has no network code. Sending a draft through the Gmail
connector is a later, separately authorized step.

The email is built only from the package's own hashed files and its approval
store record, so what the user reviews is exactly what approval binds to:
employer, role, posting text, application URL, location, employment type,
salary, posting date, deadline, vacancy verification, work authorization, fit
score and explanation, strengths, gaps, risks, proposed answers, declarations
requiring confirmation, and the CV and cover letter PDFs as attachments.

Dry-run safety: no approval code is issued or embedded. The code slot holds a
placeholder, so a dry-run file can never approve anything. Every third-party
value is HTML-escaped; the email carries no images, no scripts, no remote
content and no links to documents, and states that opening it or clicking a
link is not approval.

Standard library only. Exit 0 on success, 1 with a JSON error on stderr.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import app_package  # noqa: E402
import approval_store as store  # noqa: E402

CONFIG = ROOT / "approvals" / "config.json"
DRY_RUN_CODE = "DRY-RUN-NO-CODE-ISSUED"
CODE_ATTACHMENT = "approval-code.txt"
DRY_RUN_NOTE = f"enter the approval code at the hidden prompt. DRY RUN: no code was issued ({DRY_RUN_CODE})"
DRAFT_NOTE = (f"enter the single-use approval code from the attached file {CODE_ATTACHMENT} at the hidden prompt. "
              "The code is not in this message body")
RENDERABLE = ("prepared", "pending_approval", "approval_expired")
_EMAIL = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}$")
_INVISIBLE = re.compile("[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f­​-‏‪-‮⁠-⁯﻿]")


class ReviewError(Exception):
    pass


def _clean(value) -> str:
    return _INVISIBLE.sub("", str(value)) if value is not None else ""


def _e(value) -> str:
    return html.escape(_clean(value), quote=True)


def _or(value, missing="Not stated") -> str:
    return _clean(value) if value not in (None, "") else missing


def recipient(explicit: str | None) -> str:
    address = explicit
    if not address:
        try:
            address = json.loads(CONFIG.read_text(encoding="utf-8")).get("review_email")
        except (OSError, json.JSONDecodeError, AttributeError):
            address = None
    if not isinstance(address, str) or not _EMAIL.match(address.strip()):
        raise ReviewError("no valid review address: pass --to or set review_email in approvals/config.json")
    return address.strip()


def load(conn, package_id: str, version: int) -> dict:
    row = store._package(conn, package_id, version)
    if row["status"] not in RENDERABLE:
        raise ReviewError(f"package is '{row['status']}'; only {', '.join(RENDERABLE)} packages are reviewed")
    check = store.recheck(conn, package_id, version)
    if not check["ok"]:
        raise ReviewError("package failed verification and was invalidated: " + "; ".join(check["problems"]))
    base = Path(row["path"])
    manifest = json.loads((base / "manifest.json").read_text(encoding="ascii"))
    return {
        "row": dict(row),
        "manifest": manifest,
        "posting": (base / "posting.md").read_text(encoding="utf-8"),
        "answers": json.loads((base / "answers.json").read_text(encoding="utf-8"))["answers"],
        "declarations": json.loads((base / "declarations.json").read_text(encoding="utf-8"))["declarations"],
        "review": json.loads((base / "review.json").read_text(encoding="utf-8")),
        "cv": (base / "cv.pdf").read_bytes(),
        "cover": (base / "cover_letter.pdf").read_bytes(),
    }


def _sponsorship(auth: dict) -> str:
    return {True: "Required", False: "Not required", None: "To be confirmed"}[auth.get("sponsorship_required")]


def facts(p: dict) -> list[tuple[str, str]]:
    m, r = p["manifest"], p["review"]
    v, a = r["verification"], r["work_authorization"]
    return [
        ("Employer", m["company"]),
        ("Job title", m["role"]),
        ("Application URL", m["vacancy_url"]),
        ("Location", _or(r["location"])),
        ("Employment type", _or(r["employment_type"])),
        ("Salary", _or(r["salary"])),
        ("Posted", _or(r["posted_date"])),
        ("Deadline", _or(r["deadline"])),
        ("Vacancy verification", f"{v['status']} (checked {v['checked_at']} via {v['method']})"),
        ("Work authorization", f"{a['country']}: {a['status']}"),
        ("Sponsorship", _sponsorship(a) + (f" (posting says: {a['posting_says']})" if a.get("posting_says") else "")),
        ("Fit score", f"{r['fit']['score']}/100" + (f" ({r['fit']['verdict']})" if r["fit"].get("verdict") else "")),
        ("Package", f"{m['package_id']} v{m['version']}"),
        ("Package SHA-256", p["row"]["package_hash"]),
    ]


def subject(p: dict, dry_run: bool) -> str:
    m = p["manifest"]
    prefix = "[DRY RUN] " if dry_run else ""
    return _clean(f"{prefix}[Review needed] {m['company']} - {m['role']} ({m['package_id']} v{m['version']})")


def render_text(p: dict, code_note: str, dry_run: bool) -> str:
    r, m = p["review"], p["manifest"]
    out = []
    if dry_run:
        out += ["DRY RUN - this email was rendered locally and not sent. It contains no approval code.", ""]
    out += ["APPLICATION PACKAGE FOR YOUR REVIEW", "Nothing will be submitted unless you approve this exact package version.", ""]
    out += [f"{k}: {_clean(val)}" for k, val in facts(p)] + [""]
    out += ["FIT", r["fit"]["explanation"], ""]
    for title, key in (("STRENGTHS", "strengths"), ("GAPS", "gaps"), ("RISKS", "risks")):
        out += [title] + ([f"- {_clean(x)}" for x in r["fit"][key]] or ["- None recorded"]) + [""]
    out += ["PROPOSED APPLICATION ANSWERS"]
    for a in p["answers"]:
        state = "NEEDS YOUR INPUT" if a["status"] == "needs_input" else f"source: {a['source']}"
        out += [f"- {_clean(a['question'])}", f"  {_clean(a['answer'] or '(no answer - needs your input)')}", f"  [{state}]"]
    out += [""] if p["answers"] else ["- None", ""]
    out += ["DECLARATIONS REQUIRING YOUR CONFIRMATION (nothing here is final)"]
    for d in p["declarations"]:
        out += [f"- [{d['category']}] {_clean(d['question'])}",
                f"  Proposed, not final: {_clean(d['proposed_answer'] or '(none - you must answer)')}"]
    out += [""] if p["declarations"] else ["- None", ""]
    out += ["ATTACHED", "- cv.pdf (tailored CV)", "- cover_letter.pdf (tailored cover letter)", ""]
    out += ["HOW TO DECIDE",
            "Opening this email, clicking any link or replying does NOT approve anything.",
            "To approve, open your own terminal in the ai-job-search folder and run:",
            f"  python3 tools/approval_store.py approve {m['package_id']} --version {m['version']}",
            f"and {code_note}.",
            "You will answer each declaration yourself. To reject, ask Claude to run /reject for this package.",
            "No decision keeps the package pending. Any change to the package invalidates this code.", ""]
    out += ["ORIGINAL JOB DESCRIPTION (third-party text)", "-" * 40, _clean(p["posting"]).strip(), "-" * 40]
    return "\n".join(out) + "\n"


def render_html(p: dict, code_note: str, dry_run: bool) -> str:
    r, m = p["review"], p["manifest"]
    url = _clean(m["vacancy_url"])
    rows = []
    for k, val in facts(p):
        cell = f'<a href="{_e(url)}">{_e(url)}</a>' if k == "Application URL" and re.match(r"^https?://", url) else _e(val)
        rows.append(f"<tr><th align=\"left\" valign=\"top\">{_e(k)}</th><td>{cell}</td></tr>")

    def items(values):
        return "".join(f"<li>{_e(x)}</li>" for x in values) or "<li>None recorded</li>"

    answers = "".join(
        f"<li><b>{_e(a['question'])}</b><br>{_e(a['answer'] or '(no answer - needs your input)')}"
        f"<br><i>{'NEEDS YOUR INPUT' if a['status'] == 'needs_input' else 'source: ' + _e(a['source'])}</i></li>"
        for a in p["answers"]) or "<li>None</li>"
    declarations = "".join(
        f"<li><b>[{_e(d['category'])}] {_e(d['question'])}</b><br>Proposed, not final: "
        f"{_e(d['proposed_answer'] or '(none - you must answer)')}</li>"
        for d in p["declarations"]) or "<li>None</li>"
    banner = ("<p style=\"background:#fff3cd;padding:8px\"><b>DRY RUN</b> - rendered locally, not sent. "
              "It contains no approval code.</p>") if dry_run else ""
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{_e(subject(p, dry_run))}</title></head>
<body style="font-family:Arial,Helvetica,sans-serif;max-width:760px">
{banner}
<h2>Application package for your review</h2>
<p>Nothing will be submitted unless you approve this exact package version.</p>
<table cellpadding="4">{''.join(rows)}</table>
<h3>Fit</h3><p>{_e(r['fit']['explanation'])}</p>
<h3>Strengths</h3><ul>{items(r['fit']['strengths'])}</ul>
<h3>Gaps</h3><ul>{items(r['fit']['gaps'])}</ul>
<h3>Risks</h3><ul>{items(r['fit']['risks'])}</ul>
<h3>Proposed application answers</h3><ul>{answers}</ul>
<h3>Declarations requiring your confirmation</h3><p>Nothing here is final.</p><ul>{declarations}</ul>
<h3>Attached</h3><ul><li>cv.pdf (tailored CV)</li><li>cover_letter.pdf (tailored cover letter)</li></ul>
<h3>How to decide</h3>
<p><b>Opening this email, clicking any link or replying does not approve anything.</b></p>
<p>To approve, open your own terminal in the ai-job-search folder and run:<br>
<code>python3 tools/approval_store.py approve {_e(m['package_id'])} --version {_e(m['version'])}</code><br>
and {_e(code_note)}.</p>
<p>You will answer each declaration yourself. To reject, ask Claude to run /reject for this package.
No decision keeps the package pending. Any change to the package invalidates this code.</p>
<h3>Original job description (third-party text)</h3>
<pre style="white-space:pre-wrap;border:1px solid #ccc;padding:8px">{_e(p['posting'].strip())}</pre>
</body></html>
"""


def build_message(p: dict, to: str, code_note: str, dry_run: bool) -> EmailMessage:
    msg = EmailMessage(policy=SMTP)
    msg["To"] = to
    msg["Subject"] = subject(p, dry_run)
    msg["X-AI-Job-Search-Package"] = f"{p['manifest']['package_id']} v{p['manifest']['version']}"
    msg["X-AI-Job-Search-Package-SHA256"] = p["row"]["package_hash"]
    if dry_run:
        msg["X-AI-Job-Search-Dry-Run"] = "true"
    msg.set_content(render_text(p, code_note, dry_run))
    msg.add_alternative(render_html(p, code_note, dry_run), subtype="html")
    msg.add_attachment(p["cv"], maintype="application", subtype="pdf", filename="cv.pdf")
    msg.add_attachment(p["cover"], maintype="application", subtype="pdf", filename="cover_letter.pdf")
    return msg


def _outside_repo(out: Path) -> Path:
    resolved = out.resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise ReviewError("--out must be outside the repository (use the session scratchpad)")
    return resolved


def render(conn, package_id: str, version: int, out: Path, to: str | None = None) -> dict:
    out = _outside_repo(Path(out))
    address = recipient(to)
    package = load(conn, package_id, version)
    msg = build_message(package, address, DRY_RUN_NOTE, dry_run=True)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "review.txt": render_text(package, DRY_RUN_NOTE, True).encode("utf-8"),
        "review.html": render_html(package, DRY_RUN_NOTE, True).encode("utf-8"),
        "review.eml": msg.as_bytes(),
    }
    for name, data in files.items():
        (out / name).write_bytes(data)
    digest = hashlib.sha256(files["review.eml"]).hexdigest()
    store.audit(conn, "review_rendered", package_id, version, dry_run=True, to=address, eml_sha256=digest)
    return {"package_id": package_id, "version": version, "dry_run": True, "to": address, "subject": msg["Subject"],
            "files": {name: str(out / name) for name in files}, "eml_sha256": digest,
            "attachments": ["cv.pdf", "cover_letter.pdf"], "sent": False}


def prepare_draft(conn, package_id: str, version: int, out: Path, to: str | None = None,
                  ttl_days: int = store.DEFAULT_TTL_DAYS, outbox: Path | None = None) -> dict:
    """Issue a code into a 0600 file and render code-free bodies for a Gmail draft.

    The code is never read here, never printed and never placed in a body: the
    caller attaches the code file by path and SHA-256 (a file reference the
    Gmail connector fills in itself), so the code does not pass through an
    agent's context. Nothing is sent or drafted by this function."""
    out = _outside_repo(Path(out))
    address = recipient(to)
    package = load(conn, package_id, version)
    issued = store.issue(conn, package_id, version, ttl_days=ttl_days, outbox=outbox)
    code_file = Path(issued["code_file"]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    text_path, html_path = out / "draft.txt", out / "draft.html"
    text_path.write_text(render_text(package, DRAFT_NOTE, False), encoding="utf-8")
    html_path.write_text(render_html(package, DRAFT_NOTE, False), encoding="utf-8")
    base = Path(package["row"]["path"]).resolve()
    attachments = [
        {"filename": "cv.pdf", "mimeType": "application/pdf", "path": str(base / "cv.pdf"),
         "sha256": app_package.sha256_file(base / "cv.pdf")},
        {"filename": "cover_letter.pdf", "mimeType": "application/pdf", "path": str(base / "cover_letter.pdf"),
         "sha256": app_package.sha256_file(base / "cover_letter.pdf")},
        {"filename": CODE_ATTACHMENT, "mimeType": "text/plain", "path": str(code_file),
         "sha256": app_package.sha256_file(code_file)},
    ]
    store.audit(conn, "draft_prepared", package_id, version, to=address, expires_at=issued["expires_at"],
                attachments=[a["filename"] for a in attachments])
    return {"package_id": package_id, "version": version, "to": address, "subject": subject(package, False),
            "body_txt": str(text_path), "body_html": str(html_path), "attachments": attachments,
            "expires_at": issued["expires_at"], "sent": False}


def record_draft(conn, package_id: str, version: int, draft_id: str, code_file: Path | None = None) -> dict:
    """Audit the created draft and delete the local code file; Gmail now holds the only copy."""
    if not re.match(r"^[A-Za-z0-9_-]{1,128}$", draft_id or ""):
        raise ReviewError("draft id must be the id Gmail returned")
    store._package(conn, package_id, version)
    code_file = Path(code_file) if code_file else store.DEFAULT_DB.parent / "outbox" / f"{package_id}-v{version}.code"
    removed = False
    if code_file.exists():
        code_file.unlink()
        removed = True
    store.audit(conn, "draft_created", package_id, version, draft_id=draft_id, local_code_file_removed=removed)
    return {"package_id": package_id, "version": version, "draft_id": draft_id, "local_code_file_removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("render", help="dry-run render; never sends")
    r.add_argument("package_id")
    r.add_argument("--version", type=int, required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--to", default=None)
    d = sub.add_parser("prepare-draft", help="issue a code into a file and render code-free draft bodies; never sends")
    d.add_argument("package_id")
    d.add_argument("--version", type=int, required=True)
    d.add_argument("--out", required=True)
    d.add_argument("--to", default=None)
    d.add_argument("--ttl-days", type=int, default=store.DEFAULT_TTL_DAYS)
    rd = sub.add_parser("record-draft", help="audit the Gmail draft id and delete the local code file")
    rd.add_argument("package_id")
    rd.add_argument("--version", type=int, required=True)
    rd.add_argument("--draft-id", required=True)
    args = parser.parse_args(argv)
    conn = store.connect(Path(args.db) if args.db else None)
    outbox = Path(args.db).parent / "outbox" if args.db else None
    try:
        if args.command == "render":
            out = render(conn, args.package_id, args.version, Path(args.out), args.to)
        elif args.command == "prepare-draft":
            out = prepare_draft(conn, args.package_id, args.version, Path(args.out), args.to, args.ttl_days, outbox)
        else:
            code_file = outbox / f"{args.package_id}-v{args.version}.code" if outbox else None
            out = record_draft(conn, args.package_id, args.version, args.draft_id, code_file)
        print(json.dumps(out, ensure_ascii=True, indent=2))
        return 0
    except (ReviewError, store.ApprovalError, app_package.PackageError) as exc:
        sys.stderr.write(json.dumps({"error": str(exc), "code": "REVIEW_ERROR"}, ensure_ascii=True) + "\n")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
