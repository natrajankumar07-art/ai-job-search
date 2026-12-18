#!/usr/bin/env python3
"""Build and verify an immutable, hashed application package for review.

Run: python3 tools/app_package.py build --company C --role R --vacancy-url URL
         --posting posting.md --cv cv.pdf --cover cover.pdf
         --answers answers.json --declarations declarations.json --review review.json
     python3 tools/app_package.py verify <package_dir>

A package is one version of everything the user is asked to approve for one
vacancy: the cleaned posting text, the tailored CV and cover letter PDFs, the
proposed application answers, the declarations that need the user's own
answer, and review.json: the fit evaluation and vacancy facts the review email
shows (fit score, strengths, gaps, risks, location, employment type, salary,
posting date, deadline, verification status, work authorization). `build` copies them into
documents/applications/<company>_<role>/package/v<N>/ (gitignored), writes a
canonical manifest of every file's SHA-256, and prints the package hash: the
SHA-256 of that canonical manifest. Any byte change to any file therefore
changes the hash, and `verify` detects it.

Declarations are never finalized here. Every entry in declarations.json is
stored with requires_confirmation true and final false; an input that claims
final true is refused. Only the user's own answer, given at approval time in
tools/approval_store.py, finalizes one. answers.json may not carry a sensitive
category (salary, visa, consent, ...): such a question belongs in
declarations.json, so it cannot slip through as an ordinary answer.

The fit score must be the latest evaluation, not a copy from an earlier package
version: when job_search_tracker.csv has a fit_rating for this company and role
(written by /apply Step 1 and refreshed on every redraft), build refuses a
review.fit.score that differs from it. A fit.verdict must name the band that
score falls in (rank_state.BANDS), so a stale "strong fit" cannot sit next to
a lower score.

Standard library only. Exit 0 on success, 1 with a JSON error on stderr.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from job_key import make_key  # noqa: E402
from rank_state import band as fit_band  # noqa: E402

SCHEMA = 1
APPLICATIONS_DIR = ROOT / "documents" / "applications"

# Questions whose answer is a personal, legal, eligibility or financial
# statement. They are never auto-finalized (approval refinement 3).
SENSITIVE_CATEGORIES = frozenset({
    "personal",
    "legal",
    "eligibility",
    "work_authorization",
    "visa_sponsorship",
    "salary",
    "criminal_background",
    "consent",
    "disability_diversity",
    "relocation",
    "prior_application",
    "references",
    "other_sensitive",
})
# Ordinary answers grounded in the candidate profile.
ANSWER_CATEGORIES = frozenset({"motivation", "experience", "skills", "education", "profile_fact", "other"})

PACKAGE_FILES = ("posting.md", "cv.pdf", "cover_letter.pdf", "answers.json", "declarations.json", "review.json")
VERIFICATION_STATUSES = ("open", "likely_closed", "unverified")
MANIFEST = "manifest.json"
MANIFEST_HASH = "manifest.sha256"


class PackageError(ValueError):
    """A package input or package directory that fails validation."""


def canonical_json(value) -> bytes:
    """The one byte encoding every hash in this workflow is taken over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def normalize_posting(text: str) -> str:
    """Posting text with cosmetic differences folded: NFC, line endings, whitespace runs.

    Any remaining difference is treated as material (the strict default)."""
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def posting_fingerprint(text: str) -> str:
    return sha256_bytes(normalize_posting(text).encode("utf-8"))


def folder_name(company: str, role: str) -> str:
    """documents/README.md 'Subfolder naming' rule."""
    raw = f"{company}_{role}".lower().replace(" ", "_")
    name = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "", raw)).strip("_")
    if not name:
        raise PackageError("company and role must contain at least one letter or digit")
    return name


def package_id(vacancy_key: str) -> str:
    """Stable across versions of one vacancy; the version tells them apart."""
    return "pkg_" + sha256_bytes(vacancy_key.encode("utf-8"))[:16]


def _load_json(path: Path, what: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(f"{what}: cannot read JSON ({exc.__class__.__name__})") from None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def validate_answers(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("answers"), list):
        raise PackageError('answers.json must be {"answers": [...]}')
    seen, out = set(), []
    for i, item in enumerate(data["answers"]):
        if not isinstance(item, dict):
            raise PackageError(f"answers[{i}] is not an object")
        aid, question, category = _text(item.get("id")), _text(item.get("question")), _text(item.get("category"))
        if not aid or aid in seen:
            raise PackageError(f"answers[{i}] needs a unique non-empty id")
        seen.add(aid)
        if not question:
            raise PackageError(f"answers[{aid}] needs the question text")
        if category in SENSITIVE_CATEGORIES:
            raise PackageError(
                f"answers[{aid}] has sensitive category '{category}': put it in declarations.json, "
                "where only the user's own answer can finalize it"
            )
        if category not in ANSWER_CATEGORIES:
            raise PackageError(f"answers[{aid}] category must be one of {sorted(ANSWER_CATEGORIES)}")
        status = _text(item.get("status"))
        if status not in ("proposed", "needs_input"):
            raise PackageError(f"answers[{aid}] status must be 'proposed' or 'needs_input'")
        answer, source = _text(item.get("answer")), _text(item.get("source"))
        if status == "proposed" and (not answer or not source):
            raise PackageError(
                f"answers[{aid}] is proposed but lacks an answer or the profile source it rests on; "
                "mark it needs_input instead of inventing one"
            )
        out.append({
            "id": aid, "question": question, "category": category, "status": status,
            "answer": answer or None, "source": source or None,
        })
    return {"answers": out}


def validate_declarations(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("declarations"), list):
        raise PackageError('declarations.json must be {"declarations": [...]}')
    seen, out = set(), []
    for i, item in enumerate(data["declarations"]):
        if not isinstance(item, dict):
            raise PackageError(f"declarations[{i}] is not an object")
        did, question, category = _text(item.get("id")), _text(item.get("question")), _text(item.get("category"))
        if not did or did in seen:
            raise PackageError(f"declarations[{i}] needs a unique non-empty id")
        seen.add(did)
        if not question:
            raise PackageError(f"declarations[{did}] needs the question text")
        if category not in SENSITIVE_CATEGORIES:
            raise PackageError(f"declarations[{did}] category must be one of {sorted(SENSITIVE_CATEGORIES)}")
        if item.get("final") is True or item.get("requires_confirmation") is False:
            raise PackageError(
                f"declarations[{did}] claims to be final; only the user's answer at approval time can finalize a declaration"
            )
        out.append({
            "id": did, "question": question, "category": category,
            "proposed_answer": _text(item.get("proposed_answer")) or None,
            "basis": _text(item.get("basis")) or None,
            "requires_confirmation": True, "final": False,
        })
    return {"declarations": out}


_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _opt_text(value, what: str):
    if value is None:
        return None
    if not isinstance(value, str):
        raise PackageError(f"review.{what} must be text or null")
    return value.strip() or None


def _text_list(value, what: str) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise PackageError(f"review.{what} must be a list of non-empty strings")
    return [v.strip() for v in value]


def validate_review(data) -> dict:
    """Fit evaluation and vacancy facts shown in the review email; never invented here."""
    if not isinstance(data, dict):
        raise PackageError("review.json must be an object")
    for key in ("posted_date", "deadline"):
        value = data.get(key)
        if value is not None and not (isinstance(value, str) and _DATE.match(value)):
            raise PackageError(f"review.{key} must be YYYY-MM-DD or null (never guessed)")
    verification = data.get("verification")
    if not isinstance(verification, dict):
        raise PackageError("review.verification is required")
    v_status = _text(verification.get("status"))
    if v_status == "closed":
        raise PackageError("review.verification.status is closed: a closed vacancy is never packaged")
    if v_status not in VERIFICATION_STATUSES:
        raise PackageError(f"review.verification.status must be one of {list(VERIFICATION_STATUSES)}")
    if not _text(verification.get("checked_at")) or not _text(verification.get("method")):
        raise PackageError("review.verification needs checked_at and method")
    auth = data.get("work_authorization")
    if not isinstance(auth, dict) or not _text(auth.get("country")) or not _text(auth.get("status")):
        raise PackageError("review.work_authorization needs country and status")
    sponsorship = auth.get("sponsorship_required")
    if sponsorship not in (True, False, None):
        raise PackageError("review.work_authorization.sponsorship_required must be true, false or null")
    fit = data.get("fit")
    if not isinstance(fit, dict):
        raise PackageError("review.fit is required")
    score = fit.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100:
        raise PackageError("review.fit.score must be a whole number 0-100")
    if not _text(fit.get("explanation")):
        raise PackageError("review.fit.explanation is required")
    verdict = _opt_text(fit.get("verdict"), "fit.verdict")
    expected = fit_band(score)
    if verdict and not verdict.casefold().startswith(expected.casefold()):
        raise PackageError(f"review.fit.verdict '{verdict}' does not match score {score}, which is '{expected}'")
    return {
        "location": _opt_text(data.get("location"), "location"),
        "employment_type": _opt_text(data.get("employment_type"), "employment_type"),
        "salary": _opt_text(data.get("salary"), "salary"),
        "posted_date": data.get("posted_date"),
        "deadline": data.get("deadline"),
        "verification": {"status": v_status, "checked_at": _text(verification.get("checked_at")),
                         "method": _text(verification.get("method"))},
        "work_authorization": {"country": _text(auth.get("country")), "status": _text(auth.get("status")),
                               "sponsorship_required": sponsorship,
                               "posting_says": _opt_text(auth.get("posting_says"), "work_authorization.posting_says")},
        "fit": {"score": score, "verdict": verdict,
                "explanation": _text(fit.get("explanation")),
                "strengths": _text_list(fit.get("strengths", []), "fit.strengths"),
                "gaps": _text_list(fit.get("gaps", []), "fit.gaps"),
                "risks": _text_list(fit.get("risks", []), "fit.risks")},
    }


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


def latest_fit_rating(tracker: Path, company: str, role: str):
    """The tracker's fit_rating for this company and role, or None.

    None when the tracker is missing, has no matching row, or the value is not
    a whole number 0-100. The last matching row wins, as /apply updates one row
    per vacancy in place.
    """
    try:
        handle = open(tracker, encoding="utf-8", newline="")
    except OSError:
        return None
    key = (_fold(company), _fold(role))
    rating = None
    with handle:
        for row in csv.DictReader(handle):
            if (_fold(row.get("company") or ""), _fold(row.get("role") or "")) == key:
                value = (row.get("fit_rating") or "").strip()
                rating = int(value) if value.isdigit() and int(value) <= 100 else None
    return rating


def _check_pdf(path: Path, what: str) -> None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(5)
    except OSError:
        raise PackageError(f"{what}: file not found") from None
    if head != b"%PDF-":
        raise PackageError(f"{what}: not a PDF")


def _write_readonly(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IRGRP)
    except OSError:  # best effort; verify() is the real guarantee
        pass


def next_version(package_root: Path) -> int:
    versions = [int(p.name[1:]) for p in package_root.glob("v*") if p.is_dir() and p.name[1:].isdigit()]
    return max(versions, default=0) + 1


def build(*, company: str, role: str, vacancy_url: str, posting: Path, cv: Path, cover: Path,
          answers: Path, declarations: Path, review: Path, vacancy_id: str = "", applications_dir: Path | None = None,
          now: datetime | None = None, tracker: Path | None = None) -> dict:
    company, role, vacancy_url = _text(company), _text(role), _text(vacancy_url)
    if not company or not role:
        raise PackageError("--company and --role are required")
    if not re.match(r"^https?://", vacancy_url):
        raise PackageError("--vacancy-url must be the http(s) URL of the official posting")
    try:
        posting_text = Path(posting).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise PackageError("posting: cannot read UTF-8 text") from None
    if not normalize_posting(posting_text):
        raise PackageError("posting: empty")
    _check_pdf(Path(cv), "cv")
    _check_pdf(Path(cover), "cover")
    answers_doc = validate_answers(_load_json(answers, "answers"))
    declarations_doc = validate_declarations(_load_json(declarations, "declarations"))
    review_doc = validate_review(_load_json(review, "review"))
    if tracker is not None:
        latest = latest_fit_rating(Path(tracker), company, role)
        if latest is not None and latest != review_doc["fit"]["score"]:
            raise PackageError(
                f"review.fit.score is {review_doc['fit']['score']} but the latest evaluation in "
                f"{Path(tracker).name} is {latest}; take the score from the tracker row, never from an earlier package")

    vacancy_key = make_key(company, role, vacancy_url)
    pid = package_id(vacancy_key)
    package_root = Path(applications_dir or APPLICATIONS_DIR) / folder_name(company, role) / "package"
    package_root.mkdir(parents=True, exist_ok=True)
    version = next_version(package_root)
    target = package_root / f"v{version}"
    target.mkdir()

    contents = {
        "posting.md": posting_text.encode("utf-8"),
        "cv.pdf": Path(cv).read_bytes(),
        "cover_letter.pdf": Path(cover).read_bytes(),
        "answers.json": json.dumps(answers_doc, indent=2, ensure_ascii=False).encode("utf-8") + b"\n",
        "declarations.json": json.dumps(declarations_doc, indent=2, ensure_ascii=False).encode("utf-8") + b"\n",
        "review.json": json.dumps(review_doc, indent=2, ensure_ascii=False).encode("utf-8") + b"\n",
    }
    for name, data in contents.items():
        _write_readonly(target / name, data)

    manifest = {
        "schema": SCHEMA,
        "package_id": pid,
        "version": version,
        "company": company,
        "role": role,
        "vacancy_url": vacancy_url,
        "vacancy_id": _text(vacancy_id) or None,
        "vacancy_key": vacancy_key,
        "created_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "posting_fingerprint": posting_fingerprint(posting_text),
        "files": {name: sha256_bytes(data) for name, data in contents.items()},
    }
    manifest_bytes = canonical_json(manifest)
    package_hash = sha256_bytes(manifest_bytes)
    _write_readonly(target / MANIFEST, manifest_bytes)
    _write_readonly(target / MANIFEST_HASH, (package_hash + "\n").encode("ascii"))
    return {**manifest, "package_hash": package_hash, "path": str(target)}


def verify(package_dir: Path) -> dict:
    """Recompute the package hash from disk. Never trusts manifest.sha256 alone."""
    package_dir = Path(package_dir)
    problems: list[str] = []
    try:
        manifest_bytes = (package_dir / MANIFEST).read_bytes()
        manifest = json.loads(manifest_bytes.decode("ascii"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"ok": False, "package_hash": None, "manifest": None, "problems": ["manifest.json missing or unreadable"]}
    if canonical_json(manifest) != manifest_bytes:
        problems.append("manifest.json is not in canonical form (edited)")
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or set(files) != set(PACKAGE_FILES):
        problems.append("manifest file list is not the expected package file set")
        files = files if isinstance(files, dict) else {}
    for name, expected in sorted(files.items()):
        path = package_dir / name
        if not path.is_file():
            problems.append(f"{name}: missing")
        elif sha256_file(path) != expected:
            problems.append(f"{name}: content changed")
    extras = sorted(p.name for p in package_dir.iterdir() if p.name not in set(PACKAGE_FILES) | {MANIFEST, MANIFEST_HASH})
    if extras:
        problems.append(f"unexpected files: {', '.join(extras)}")
    package_hash = sha256_bytes(manifest_bytes)
    try:
        recorded = (package_dir / MANIFEST_HASH).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        recorded = ""
    if recorded != package_hash:
        problems.append("manifest.sha256 does not match the manifest")
    return {"ok": not problems, "package_hash": package_hash, "manifest": manifest, "problems": problems}


def _error(message: str) -> int:
    sys.stderr.write(json.dumps({"error": message, "code": "PACKAGE_ERROR"}) + "\n")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build the next package version")
    for flag in ("--company", "--role", "--vacancy-url", "--posting", "--cv", "--cover", "--answers", "--declarations", "--review"):
        b.add_argument(flag, required=True)
    b.add_argument("--vacancy-id", default="")
    b.add_argument("--tracker", default=str(ROOT / "job_search_tracker.csv"), help=argparse.SUPPRESS)
    v = sub.add_parser("verify", help="recompute and check a package's hash")
    v.add_argument("package_dir")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build(company=args.company, role=args.role, vacancy_url=args.vacancy_url,
                           posting=Path(args.posting), cv=Path(args.cv), cover=Path(args.cover),
                           answers=Path(args.answers), declarations=Path(args.declarations),
                           review=Path(args.review), vacancy_id=args.vacancy_id, tracker=Path(args.tracker))
            print(json.dumps({k: result[k] for k in ("package_id", "version", "package_hash", "path")}, ensure_ascii=True))
            return 0
        result = verify(Path(args.package_dir))
        print(json.dumps({k: result[k] for k in ("ok", "package_hash", "problems")}, ensure_ascii=True))
        return 0 if result["ok"] else 1
    except PackageError as exc:
        return _error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
