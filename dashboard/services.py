"""Read-only adapters over the existing workflow engine.

Every figure here comes from an existing tool, never a re-implementation:
  - pipeline, KPIs, funnel, stages ........ tools/report_data.load()
  - package integrity ...................... tools/app_package.verify()
  - audit chain ............................ tools/approval_store.verify_chain()

Phase 2 is strictly read-only:
  - the approvals database is opened with SQLite's read-only URI mode, so no
    call made here can change a package, a code or the audit log (note that
    approval_store.connect() and status() both write, so neither is used);
  - nothing here imports or calls approve, issue, prepare_draft, record_draft,
    record_submitted, record_failed or any network code. tests/test_dashboard.py
    enforces that by scanning this package's source.

Personal data stays on this machine: the server that renders these values binds
to 127.0.0.1 only (dashboard/server.py).
"""

from __future__ import annotations

import io
import re
import sqlite3
import sys
from contextlib import redirect_stderr
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import app_package  # noqa: E402  (verify: read-only re-hash)
import approval_store  # noqa: E402  (verify_chain: read-only; constants)
import report_data  # noqa: E402  (load: the /html-report data layer)

PACKAGE_ID = re.compile(r"^pkg_[0-9a-f]{16}$")
PROFILE_KEYS = ("Name", "Location", "LinkedIn headline", "CV language")
AUDIT_LIMIT = 50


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
        rows = [{k: r.get(k, "") for k in ("date", "company", "role", "status", "channel", "fit_rating",
                                            "deadline", "source")} | {"bucket": r["_b"],
                                                                      "stage": report_data.STAGES[r["_stage"]]}
                for r in data["rows"]]
        return {
            "today": data["today"],
            "rows": sorted(rows, key=lambda r: r["date"], reverse=True),
            "counts": {k: data["counts"].get(k, 0) for k in report_data.STATUS_ORDER},
            "funnel": data["funnel"],
            "progress_rate": data["progress_rate"],
            "rejection_rate": data["rejection_rate"],
            "unknown_statuses": sorted(s for s in data["unknown"] if s),
        }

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
        finally:
            conn.close()
        if row is None:
            return None
        info = {k: row[k] for k in ("package_id", "version", "company", "role", "vacancy_url", "status",
                                    "package_hash", "created_at", "updated_at")}
        info["events"] = [dict(e) for e in events]
        info["integrity"] = self._verify(Path(row["path"]), row["package_hash"])
        info["approve_command"] = (f"python3 tools/approval_store.py approve {package_id} --version {int(version)}"
                                   if row["status"] == "pending_approval" else None)
        return info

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
                "target_levels": levels.group(1).strip() if levels else None}
