#!/usr/bin/env python3
"""Build and verify an immutable, hashed application package for review.

Run: python3 tools/app_package.py build --company C --role R --vacancy-url URL
         --posting posting.md --cv cv.pdf --cover cover.pdf
         --answers answers.json --declarations declarations.json
     python3 tools/app_package.py verify <package_dir>

A package is one version of everything the user is asked to approve for one
vacancy: the cleaned posting text, the tailored CV and cover letter PDFs, the
proposed application answers, and the declarations that need the user's own
answer. `build` copies them into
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

Standard library only. Exit 0 on success, 1 with a JSON error on stderr.
"""

from __future__ import annotations

import argparse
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

PACKAGE_FILES = ("posting.md", "cv.pdf", "cover_letter.pdf", "answers.json", "declarations.json")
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
          answers: Path, declarations: Path, vacancy_id: str = "", applications_dir: Path | None = None,
          now: datetime | None = None) -> dict:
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
    for flag in ("--company", "--role", "--vacancy-url", "--posting", "--cv", "--cover", "--answers", "--declarations"):
        b.add_argument(flag, required=True)
    b.add_argument("--vacancy-id", default="")
    v = sub.add_parser("verify", help="recompute and check a package's hash")
    v.add_argument("package_dir")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build(company=args.company, role=args.role, vacancy_url=args.vacancy_url,
                           posting=Path(args.posting), cv=Path(args.cv), cover=Path(args.cover),
                           answers=Path(args.answers), declarations=Path(args.declarations),
                           vacancy_id=args.vacancy_id)
            print(json.dumps({k: result[k] for k in ("package_id", "version", "package_hash", "path")}, ensure_ascii=True))
            return 0
        result = verify(Path(args.package_dir))
        print(json.dumps({k: result[k] for k in ("ok", "package_hash", "problems")}, ensure_ascii=True))
        return 0 if result["ok"] else 1
    except PackageError as exc:
        return _error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
