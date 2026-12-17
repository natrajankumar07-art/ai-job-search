"""Adapters over the existing workflow engine.

Every figure here comes from an existing tool, never a re-implementation:
  - pipeline, KPIs, funnel, stages ........ tools/report_data.load()
  - package integrity ...................... tools/app_package.verify()
  - package review facts ................... tools/app_package.validate_review()
  - audit chain ............................ tools/approval_store.verify_chain()
  - journey, activity and next action ...... dashboard/progress.py, from recorded dates only
  - discovered and ranked jobs ............. tools/rank_state (load_state, verdict
                                             fallback, tracker matching, date parsing)
  - queued LLM work ........................ tools/request_queue

The one thing the dashboard writes is a request file under requests/, through
tools/request_queue. Everything else is read-only:
  - the approvals database is opened with SQLite's read-only URI mode, so no
    call made here can change a package, a code or the audit log (note that
    approval_store.connect() and status() both write, so neither is used);
  - seen_jobs.json and the tracker are only read;
  - nothing here imports or calls approve, issue, prepare_draft, record_draft,
    record_submitted, record_failed or any network code. tests/test_dashboard.py
    enforces that by scanning this package's source.

Personal data stays on this machine: the server that renders these values binds
to 127.0.0.1 only (dashboard/server.py).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import sys
from contextlib import redirect_stderr
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import app_package  # noqa: E402  (verify: read-only re-hash)
import approval_store  # noqa: E402  (verify_chain: read-only; constants)
import rank_state  # noqa: E402  (load_state and helpers: read-only)
import report_data  # noqa: E402  (load: the /html-report data layer)
import request_queue  # noqa: E402  (the only writer: requests/<id>.json)

from dashboard import progress  # noqa: E402

PACKAGE_ID = re.compile(r"^pkg_[0-9a-f]{16}$")
PROFILE_KEYS = ("Name", "Location", "LinkedIn headline", "CV language")
AUDIT_LIMIT = 50
JOB_KEY_MAX = 200
APPLICATION_ID = re.compile(r"^app_[0-9a-f]{12}$")
DOCUMENT_LABELS = {"posting.md": "Job posting", "cv.pdf": "CV", "cover_letter.pdf": "Cover letter",
                   "answers.json": "Form answers", "declarations.json": "Declarations",
                   "review.json": "Review facts"}
STALE_POSTING_DAYS = 30  # /rank rule 7
JOB_FIELDS = ("title", "company", "status", "fit", "rank_score", "rank_verdict", "language_gate", "language_note",
              "guard", "deadline", "posted_date", "employment_type", "first_seen", "rank_date", "portal",
              "fetch_attempts", "last_fetch_error", "skip_reason")


class Workspace:
    """One candidate's workspace on disk: the repository root and its approvals database."""

    def __init__(self, root: Path = ROOT, db: Path | None = None):
        self.root = Path(root).resolve()
        self.db = Path(db) if db else self.root / "approvals" / "approvals.db"
        self.applications = self.root / "documents" / "applications"

    # ------------------------------------------------------------ database (read-only)

    def _connect(self) -> sqlite3.Connection | None:
        if not self.db.is_file():
            return None
        conn = sqlite3.connect(f"file:{quote(self.db.as_posix(), safe='/')}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------ pipeline

    def pipeline(self) -> dict:
        """report_data.load() exits the process on an unreadable tracker; turn that into a message."""
        try:
            with redirect_stderr(io.StringIO()):
                data = report_data.load(str(self.root))
        except SystemExit as exc:
            return {"error": str(exc.code) if exc.code not in (None, 0) else "tracker unavailable"}
        today = date.fromisoformat(data["today"])
        packages = self._packages_by_name()
        rows = [self._application(r, data["archives"], packages, today) for r in data["rows"]]
        return {
            "today": data["today"],
            "rows": sorted(rows, key=lambda r: r["date"], reverse=True),
            "counts": {k: data["counts"].get(k, 0) for k in report_data.STATUS_ORDER},
            "funnel": data["funnel"],
            "progress_rate": data["progress_rate"],
            "rejection_rate": data["rejection_rate"],
            "unknown_statuses": sorted(s for s in data["unknown"] if s),
        }

    def _application(self, r: dict, archives: dict, packages: dict, today: date) -> dict:
        """One tracker row with its recorded activity. Notes text and contact person are never returned."""
        out = {k: r.get(k, "") for k in ("date", "company", "role", "status", "channel", "fit_rating", "deadline",
                                         "source")}
        out |= {"bucket": r["_b"], "stage": report_data.STAGES[r["_stage"]]}
        text = ""
        if r["_a"]:
            try:
                text = (Path(archives[r["_a"]][0]) / "outcome.md").read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                text = ""
        outcome = progress.parse_outcome(text, report_data.stages_section(text))
        versions = packages.get(report_data.folder_name(r["company"], r["role"]), [])
        events = self._events(versions)
        info = progress.application(r, outcome, events, today)
        identity = "\x1f".join((r["company"], r["role"], r["date"], r["source"]))
        out["id"] = "app_" + hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:12]
        out["info"], out["outcome"] = info, outcome
        out["package"] = versions[0] if versions else None
        # A drafted row's next step is its package's next step, which needs the live integrity check.
        pkg = self.package(versions[0]["package_id"], versions[0]["version"]) if versions and info["status"] == "drafted" else None
        out["next"] = progress.application_next(r, info, pkg)
        return out

    def application(self, application_id: str) -> dict | None:
        if not APPLICATION_ID.match(application_id or ""):
            return None
        return next((r for r in self.pipeline().get("rows", []) if r["id"] == application_id), None)

    def _packages_by_name(self) -> dict[str, list[dict]]:
        """Package versions keyed like the tracker's archive folders, newest version first."""
        out: dict[str, list[dict]] = {}
        for p in sorted(self.packages(), key=lambda p: p["version"], reverse=True):
            out.setdefault(report_data.folder_name(p["company"], p["role"]), []).append(p)
        return out

    def _events(self, versions: list[dict]) -> list[dict]:
        conn = self._connect() if versions else None
        if conn is None:
            return []
        try:
            found = [dict(e) for p in versions for e in conn.execute(
                "SELECT seq, at, event, version FROM audit WHERE package_id=? AND version=?",
                (p["package_id"], p["version"]))]
            return sorted(found, key=lambda e: e["seq"])
        finally:
            conn.close()

    def _tracker_outcome(self, company: str, role: str) -> str | None:
        """The tracker status recorded for a package's company and role, if any."""
        try:
            with redirect_stderr(io.StringIO()):
                rows = rank_state.tracker_rows(self.root / "job_search_tracker.csv")
        except SystemExit:
            return None
        key = report_data.folder_name(company, role)
        found = [r for r in rows if report_data.folder_name(r.get("company") or "", r.get("role") or "") == key]
        return progress.status_key(found[-1].get("status")) or None if found else None

    # ------------------------------------------------------------ packages

    def packages(self) -> list[dict]:
        conn = self._connect()
        if conn is None:
            return []
        try:
            rows = conn.execute("SELECT package_id, version, company, role, status, package_hash, updated_at "
                                "FROM packages ORDER BY updated_at DESC, version DESC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def package(self, package_id: str, version: int) -> dict | None:
        if not PACKAGE_ID.match(package_id or ""):
            return None
        conn = self._connect()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT * FROM packages WHERE package_id=? AND version=?",
                               (package_id, int(version))).fetchone()
            events = conn.execute("SELECT seq, at, event FROM audit WHERE package_id=? AND version=? ORDER BY seq",
                                  (package_id, int(version))).fetchall()
            # Expiry times only: the code verifier and the decision are never selected.
            code = conn.execute("SELECT expires_at FROM approvals WHERE package_id=? AND version=? "
                                "ORDER BY id DESC LIMIT 1", (package_id, int(version))).fetchone()
            has_handoffs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoffs'").fetchone()
            handoff_row = conn.execute("SELECT expires_at FROM handoffs WHERE package_id=? AND version=? "
                                       "ORDER BY id DESC LIMIT 1",
                                       (package_id, int(version))).fetchone() if has_handoffs else None
        finally:
            conn.close()
        if row is None:
            return None
        now = datetime.now(timezone.utc)
        info = {k: row[k] for k in ("package_id", "version", "company", "role", "vacancy_url", "status",
                                    "package_hash", "created_at", "updated_at")}
        info["events"] = [dict(e) for e in events]
        info["integrity"] = self._verify(Path(row["path"]), row["package_hash"])
        info["recorded_status"] = row["status"]
        info["status"] = progress.effective_status(row["status"], code["expires_at"] if code else None, now)
        info["handoff_expires_at"] = handoff_row["expires_at"] if handoff_row else None
        names = [ev["event"] for ev in info["events"]]
        info["last_attempt_failed"] = "submission_failed" in names and names[-1] == "submission_failed"
        info["tracker_status"] = self._tracker_outcome(row["company"], row["role"])
        info["outcome"] = info["tracker_status"]
        info |= self._review(Path(row["path"])) if info["integrity"]["ok"] else {
            "review": None, "needs_input": 0, "declarations": 0}
        info["documents"] = [{"name": n, "label": DOCUMENT_LABELS.get(n, "Other"),
                              "type": Path(n).suffix.lstrip(".").upper() or "-"}
                             for n in info["integrity"].get("files", [])]
        info["journey"] = progress.journey(info["status"], info["integrity"]["ok"], names, info["outcome"])
        info["next"] = progress.package_next(info, now)
        command = info["next"]["command"] or ""
        info["approve_command"] = command if info["status"] == "pending_approval" and command.startswith("python3") else None
        return info

    def _review(self, path: Path) -> dict:
        """Review facts and two counts from a package that has just passed its integrity check.

        The question and answer texts, and your work-authorization status, are never returned."""
        out = {"review": None, "needs_input": 0, "declarations": 0}
        try:
            facts = app_package.validate_review(json.loads((path / "review.json").read_text(encoding="utf-8")))
            answers = json.loads((path / "answers.json").read_text(encoding="utf-8"))["answers"]
            declarations = json.loads((path / "declarations.json").read_text(encoding="utf-8"))["declarations"]
            out["needs_input"] = sum(1 for a in answers if a.get("status") == "needs_input")
            out["declarations"] = len(declarations)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return out
        facts.pop("work_authorization", None)
        out["review"] = facts
        return out

    def _verify(self, path: Path, recorded_hash: str) -> dict:
        """Re-hash the package on disk; only packages inside documents/applications are read."""
        try:
            resolved = path.resolve()
            resolved.relative_to(self.applications.resolve())
        except (OSError, ValueError):
            return {"ok": False, "reason": "package folder is outside documents/applications"}
        if not resolved.is_dir():
            return {"ok": False, "reason": "package folder is missing"}
        try:
            result = app_package.verify(resolved)
        except (OSError, app_package.PackageError) as exc:
            return {"ok": False, "reason": str(exc)}
        if not result["ok"]:
            return {"ok": False, "reason": "; ".join(result["problems"])}
        if result["package_hash"] != recorded_hash:
            return {"ok": False, "reason": "files no longer match the recorded package hash"}
        return {"ok": True, "reason": None, "files": sorted((result["manifest"] or {}).get("files", {}))}

    # ------------------------------------------------------------ audit

    def audit(self, limit: int = AUDIT_LIMIT) -> dict:
        """Chain verification plus the latest events. Event details are never shown."""
        conn = self._connect()
        if conn is None:
            return {"available": False}
        try:
            chain = approval_store.verify_chain(conn)
            events = conn.execute("SELECT seq, at, event, package_id, version FROM audit "
                                  "ORDER BY seq DESC LIMIT ?", (int(limit),)).fetchall()
        finally:
            conn.close()
        return {"available": True, "chain": chain, "events": [dict(e) for e in events]}

    # ------------------------------------------------------------ profile

    def profile(self) -> dict:
        """A summary from CLAUDE.md's Identity section. Contact details are deliberately left out."""
        path = self.root / "CLAUDE.md"
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {"available": False}
        fields = {}
        for key in PROFILE_KEYS:
            m = re.search(rf"^- \*\*{re.escape(key)}:\*\*\s*(.+)$", text, re.M)
            if m:
                fields[key] = re.sub(r"<!--.*?-->", "", m.group(1)).strip().strip('"')
        languages = []
        lang_block = re.search(r"\*\*Languages:\*\*(.*?)(?:\n- \*\*|\n###)", text, re.S)
        if lang_block:
            for lang, level in re.findall(r"^\s*\|\s*([^|\n]+?)\s*\|\s*([^|\n]+?)\s*\|\s*$", lang_block.group(1), re.M):
                if lang.lower() != "language" and not set(lang) <= set("-: "):
                    languages.append((lang, level))
        levels = re.search(r"^Target levels:\s*(.+)$", text, re.M)
        return {"available": True, "fields": fields, "languages": languages,
                "target_levels": levels.group(1).strip() if levels else None,
                "sectors": self._bullets(text, "Target Sectors"),
                "deal_breakers": self._bullets(text, "Deal-breakers")}

    @staticmethod
    def _bullets(text: str, heading: str) -> list[str]:
        block = re.search(rf"^### {re.escape(heading)}\s*\n(.*?)(?=^#|\Z)", text, re.S | re.M)
        if not block:
            return []
        return [re.sub(r"\*\*", "", b).strip() for b in re.findall(r"^- (.+)$", block.group(1), re.M)]

    # ------------------------------------------------------------ jobs (seen_jobs.json, read-only)

    def _seen(self) -> tuple[dict | None, str | None]:
        path = self.root / "job_scraper" / "seen_jobs.json"
        if not path.is_file():
            return None, "No job list yet. Run /scrape in Claude Code."
        try:
            with redirect_stderr(io.StringIO()):
                _, seen = rank_state.load_state(path)
        except SystemExit:
            return None, "seen_jobs.json could not be read."
        return seen, None

    def _tracker(self) -> tuple[set, dict]:
        try:
            with redirect_stderr(io.StringIO()):
                rows = rank_state.tracker_rows(self.root / "job_search_tracker.csv")
        except SystemExit:
            rows = []
        return rank_state.pairs_from_rows(rows), rank_state.latest_by_company(rows)

    def _job(self, key: str, entry: dict, today, pairs: set, latest: dict) -> dict:
        job = {k: entry.get(k) for k in JOB_FIELDS}
        job["key"] = key
        job["url"] = entry.get("url")
        place = entry.get("location")
        job["place"] = place if isinstance(place, str) and place not in ("PASS", "FAIL", "FLAG") else None
        job["location_verdict"] = rank_state.entry_location_verdict(entry)
        for k in ("strengths", "gaps"):
            v = entry.get(k)
            job[k] = [str(x) for x in v][:5] if isinstance(v, list) else []
        flags = []
        deadline = rank_state.parse_iso(entry.get("deadline"))
        if deadline:
            days = (deadline - today).days
            if days < 0:
                flags.append(("bad", "deadline passed"))
            elif days <= rank_state.URGENT_DAYS:
                flags.append(("warn", f"closes in {days} days"))
        posted = rank_state.parse_iso(entry.get("posted_date"))
        if posted and (today - posted).days > STALE_POSTING_DAYS:
            flags.append(("warn", f"posted {posted.isoformat()}"))
        if job["location_verdict"] in ("FAIL", "FLAG"):
            flags.append(("bad" if job["location_verdict"] == "FAIL" else "warn", f"location {job['location_verdict']}"))
        if job["language_gate"] in ("FAIL", "FLAG"):
            flags.append(("bad" if job["language_gate"] == "FAIL" else "warn", f"language {job['language_gate']}"))
        if job["guard"] and job["guard"] != "clean":
            flags.append(("warn", "posting guard flagged"))
        norm_pair = (rank_state.norm(entry.get("company")), rank_state.norm(entry.get("title")))
        job["in_tracker"] = norm_pair in pairs
        prior = latest.get(rank_state.company_key(entry.get("company")))
        if job["in_tracker"]:
            flags.append(("info", "in your tracker"))
        elif prior:
            flags.append(("info", f"earlier application: {prior.get('status') or 'unknown'}"))
        job["prior"] = prior
        job["flags"] = flags
        job["vetoed"] = "FAIL" in (job["location_verdict"], job["language_gate"])
        return job

    def jobs(self) -> dict:
        """Discovery and ranking: every seen job, grouped as /rank presents them."""
        seen, error = self._seen()
        if error:
            return {"error": error}
        today = date.today()
        pairs, latest = self._tracker()
        jobs = [self._job(k, v, today, pairs, latest) for k, v in seen.items()]
        def score(j):
            return j["rank_score"] if isinstance(j["rank_score"], (int, float)) else -1
        ranked = sorted((j for j in jobs if j["status"] == "ranked"), key=score, reverse=True)
        groups = {
            "shortlist": [j for j in ranked if not j["vetoed"]],
            "vetoed": [j for j in ranked if j["vetoed"]],
            "new": [j for j in jobs if j["status"] == "new"],
            "unreachable": [j for j in jobs if j["status"] == "unreachable"],
            "expired": [j for j in jobs if j["status"] == "expired"],
            "skipped": [j for j in jobs if j["status"] == "skipped"],
        }
        groups["other"] = [j for j in jobs if j["status"] not in ("ranked", "new", "unreachable", "expired", "skipped")]
        return {"today": today.isoformat(), "total": len(jobs), "groups": groups}

    def job(self, key: str) -> dict | None:
        if not isinstance(key, str) or not key or len(key) > JOB_KEY_MAX:
            return None
        seen, error = self._seen()
        if error or key not in seen:
            return None
        pairs, latest = self._tracker()
        job = self._job(key, seen[key], date.today(), pairs, latest)
        job["requests"] = [r for r in self.requests()["requests"] if (r.get("job") or {}).get("key") == key]
        return job

    # ------------------------------------------------------------ request queue

    def requests(self) -> dict:
        return request_queue.list_requests(self.root)

    def request(self, request_id: str) -> dict | None:
        try:
            doc = request_queue.get(self.root, request_id)
        except request_queue.QueueError:
            return None
        if doc is None:
            return None
        doc = dict(doc)
        doc["result"] = request_queue.result_text(self.root, doc["id"]) if doc.get("result_file") else None
        return doc

    def queue(self, kind: str, job_key: str | None) -> dict:
        """Raises request_queue.QueueError with a message that is safe to show."""
        return request_queue.create(self.root, kind, job_key or None, by="dashboard")

    def cancel(self, request_id: str) -> dict:
        return request_queue.cancel(self.root, request_id, by="dashboard")
