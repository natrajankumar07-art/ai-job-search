"""Offline tests for the application approval workflow (tools/app_package.py,
tools/approval_store.py). No network, no email, no submission."""

import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import app_package  # noqa: E402
import approval_store as store  # noqa: E402
import review_email  # noqa: E402
import handoff  # noqa: E402

T0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
REVIEW = {
    "location": "Dubai, UAE", "employment_type": "full_time", "salary": None,
    "posted_date": "2026-12-10", "deadline": None,
    "verification": {"status": "open", "checked_at": "2026-12-12T09:00:00Z", "method": "employer careers page"},
    "work_authorization": {"country": "United Arab Emirates", "status": "new employer must sponsor the employment visa",
                           "sponsorship_required": True, "posting_says": None},
    "fit": {"score": 82, "verdict": "strong fit", "explanation": "AI strategy role matching the Arnifi scope.",
            "strengths": ["AI transformation ownership"], "gaps": ["Fewer years than asked"], "risks": ["Deadline unknown"]},
}
PDF = b"%PDF-1.7\n%test\n"


def _writable(path: Path) -> None:
    for p in path.rglob("*"):
        try:
            os.chmod(p, stat.S_IRWXU)
        except OSError:
            pass


class Workspace(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="approval-test-"))
        self.apps = self.tmp / "applications"
        self.inputs = self.tmp / "inputs"
        self.inputs.mkdir()
        (self.inputs / "posting.md").write_text("AI Strategy Manager\n\nLead   AI adoption.\n", encoding="utf-8")
        (self.inputs / "cv.pdf").write_bytes(PDF + b"cv")
        (self.inputs / "cover.pdf").write_bytes(PDF + b"cover")
        self.write_answers([{"id": "why", "question": "Why us?", "category": "motivation", "status": "proposed",
                             "answer": "Because of the AI roadmap.", "source": "01-candidate-profile.md"}])
        self.write_declarations([{"id": "visa", "question": "Do you need sponsorship?", "category": "visa_sponsorship",
                                  "proposed_answer": "Yes", "basis": "CLAUDE.md"}])
        self.write_review(REVIEW)
        self.db = self.tmp / "state" / "approvals.db"
        self.conn = store.connect(self.db)
        self.outbox = self.tmp / "outbox"

    def tearDown(self):
        self.conn.close()
        _writable(self.tmp)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_answers(self, items):
        (self.inputs / "answers.json").write_text(json.dumps({"answers": items}), encoding="utf-8")

    def write_declarations(self, items):
        (self.inputs / "declarations.json").write_text(json.dumps({"declarations": items}), encoding="utf-8")

    def write_review(self, data):
        (self.inputs / "review.json").write_text(json.dumps(data), encoding="utf-8")

    def build(self, now=T0, **overrides):
        args = dict(company="Acme Corp", role="AI Strategy Manager", vacancy_url="https://careers.acme.example/jobs/123",
                    posting=self.inputs / "posting.md", cv=self.inputs / "cv.pdf", cover=self.inputs / "cover.pdf",
                    answers=self.inputs / "answers.json", declarations=self.inputs / "declarations.json",
                    review=self.inputs / "review.json", applications_dir=self.apps, now=now)
        args.update(overrides)
        return app_package.build(**args)

    def registered(self, now=T0):
        built = self.build(now=now)
        store.register(self.conn, Path(built["path"]), now=now)
        return built

    def issued(self, now=T0, ttl=7):
        built = self.registered(now)
        info = store.issue(self.conn, built["package_id"], built["version"], ttl_days=ttl, outbox=self.outbox, now=now)
        code = Path(info["code_file"]).read_text(encoding="ascii").strip()
        return built, code

    def tamper(self, built, name="cv.pdf", data=PDF + b"edited"):
        path = Path(built["path"]) / name
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        path.write_bytes(data)

    def pkg_status(self, built):
        return store._package(self.conn, built["package_id"], built["version"])["status"]


class PackageTests(Workspace):
    def test_build_is_versioned_and_verifies(self):
        first = self.build()
        second = self.build()
        self.assertEqual((first["version"], second["version"]), (1, 2))
        self.assertEqual(first["package_id"], second["package_id"])
        self.assertTrue(first["path"].endswith(os.path.join("acme_corp_ai_strategy_manager", "package", "v1")))
        result = app_package.verify(Path(first["path"]))
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["package_hash"], first["package_hash"])

    def test_hash_is_deterministic_for_identical_inputs(self):
        a = self.build()
        b_dir = self.tmp / "other"
        b = self.build(applications_dir=b_dir)
        self.assertEqual(a["package_hash"], b["package_hash"])

    def test_any_byte_change_is_detected(self):
        for name in app_package.PACKAGE_FILES:
            with self.subTest(file=name):
                built = self.build()
                self.tamper(built, name, b"%PDF-changed" if name.endswith(".pdf") else b"{}")
                result = app_package.verify(Path(built["path"]))
                self.assertFalse(result["ok"])
                self.assertTrue(any(name in p for p in result["problems"]))

    def test_extra_file_and_edited_manifest_are_detected(self):
        built = self.build()
        (Path(built["path"]) / "extra.txt").write_text("x", encoding="utf-8")
        self.assertFalse(app_package.verify(Path(built["path"]))["ok"])
        built = self.build()
        manifest = Path(built["path"]) / "manifest.json"
        os.chmod(manifest, stat.S_IRUSR | stat.S_IWUSR)
        data = json.loads(manifest.read_text(encoding="ascii"))
        data["company"] = "Other"
        manifest.write_text(json.dumps(data, indent=2), encoding="ascii")
        self.assertFalse(app_package.verify(Path(built["path"]))["ok"])

    def test_posting_fingerprint_ignores_only_cosmetic_whitespace(self):
        base = app_package.posting_fingerprint("Lead AI adoption.\nApply now.")
        self.assertEqual(base, app_package.posting_fingerprint("Lead  AI adoption.\r\nApply now.  \n\n\n"))
        self.assertNotEqual(base, app_package.posting_fingerprint("Lead AI adoption.\nApply soon."))

    def test_sensitive_category_refused_in_answers(self):
        for category in sorted(app_package.SENSITIVE_CATEGORIES):
            with self.subTest(category=category):
                self.write_answers([{"id": "q", "question": "Expected salary?", "category": category,
                                     "status": "proposed", "answer": "x", "source": "y"}])
                with self.assertRaisesRegex(app_package.PackageError, "declarations.json"):
                    self.build()

    def test_unsupported_answer_must_be_needs_input(self):
        self.write_answers([{"id": "q", "question": "Years of ML ops?", "category": "experience",
                             "status": "proposed", "answer": "5 years", "source": ""}])
        with self.assertRaisesRegex(app_package.PackageError, "needs_input"):
            self.build()

    def test_declarations_are_never_final(self):
        built = self.build()
        stored = json.loads((Path(built["path"]) / "declarations.json").read_text(encoding="utf-8"))
        self.assertTrue(all(d["requires_confirmation"] and not d["final"] for d in stored["declarations"]))
        for claim in ({"final": True}, {"requires_confirmation": False}):
            with self.subTest(claim=claim):
                self.write_declarations([{"id": "c", "question": "Criminal record?", "category": "criminal_background", **claim}])
                with self.assertRaisesRegex(app_package.PackageError, "final"):
                    self.build()

    def test_non_sensitive_category_refused_in_declarations(self):
        self.write_declarations([{"id": "d", "question": "Why us?", "category": "motivation"}])
        with self.assertRaises(app_package.PackageError):
            self.build()

    def test_inputs_validated(self):
        (self.inputs / "cv.pdf").write_bytes(b"not a pdf")
        with self.assertRaisesRegex(app_package.PackageError, "cv"):
            self.build()
        (self.inputs / "cv.pdf").write_bytes(PDF)
        with self.assertRaisesRegex(app_package.PackageError, "vacancy-url"):
            self.build(vacancy_url="javascript:alert(1)")
        with self.assertRaises(app_package.PackageError):
            self.build(company="!!!", role="???")
        self.assertFalse(self.apps.exists() and any(self.apps.rglob("manifest.json")))


class TokenTests(Workspace):
    def test_code_is_long_random_and_never_stored(self):
        built, code = self.issued()
        self.assertGreaterEqual(len(code), 43)
        _, code2 = self.issued()
        self.assertNotEqual(code, code2)
        mode = stat.S_IMODE(os.stat(self.outbox / f"{built['package_id']}-v{built['version']}.code").st_mode)
        if os.name != "nt":
            self.assertEqual(mode, 0o600)
        dump = "\n".join(self.conn.iterdump())
        self.assertNotIn(code, dump)
        self.assertNotIn(code2, dump)

    def test_approve_happy_path_binds_declarations(self):
        built, code = self.issued()
        out = store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes, sponsorship needed"}, now=T0)
        self.assertEqual(out["status"], "approved")
        self.assertEqual(self.pkg_status(built), "approved")
        row = self.conn.execute("SELECT * FROM approvals WHERE decision='approved'").fetchone()
        self.assertEqual(json.loads(row["declaration_answers"]), {"visa": "Yes, sponsorship needed"})

    def test_code_is_single_use(self):
        built, code = self.issued()
        store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)
        with self.assertRaises(store.ApprovalError):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)

    def test_wrong_code_refused_and_revoked_after_five(self):
        built, code = self.issued()
        for _ in range(store.MAX_FAILED_ATTEMPTS):
            with self.assertRaisesRegex(store.ApprovalError, "does not match"):
                store.approve(self.conn, built["package_id"], built["version"], "wrong", {"visa": "Yes"}, now=T0)
        with self.assertRaisesRegex(store.ApprovalError, "no active approval code"):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)

    def test_code_bound_to_package_version(self):
        built, code_v1 = self.issued()
        # Version 2 supersedes v1; v1's code must not approve v2.
        v2 = self.registered()
        store.issue(self.conn, v2["package_id"], v2["version"], outbox=self.outbox, now=T0)
        self.assertEqual(self.pkg_status(built), "superseded")
        with self.assertRaisesRegex(store.ApprovalError, "does not match"):
            store.approve(self.conn, v2["package_id"], v2["version"], code_v1, {"visa": "Yes"}, now=T0)
        with self.assertRaisesRegex(store.ApprovalError, "superseded"):
            store.approve(self.conn, built["package_id"], built["version"], code_v1, {"visa": "Yes"}, now=T0)

    def test_expiry(self):
        built, code = self.issued(ttl=7)
        later = T0 + timedelta(days=7, seconds=1)
        with self.assertRaisesRegex(store.ApprovalError, "approval_expired"):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=later)
        info = store.issue(self.conn, built["package_id"], built["version"], outbox=self.outbox, now=later)
        fresh = Path(info["code_file"]).read_text(encoding="ascii").strip()
        store.approve(self.conn, built["package_id"], built["version"], fresh, {"visa": "Yes"}, now=later)
        self.assertEqual(self.pkg_status(built), "approved")

    def test_ttl_bounds(self):
        built = self.registered()
        for ttl in (0, 31):
            with self.assertRaises(store.ApprovalError):
                store.issue(self.conn, built["package_id"], built["version"], ttl_days=ttl, outbox=self.outbox, now=T0)

    def test_material_change_invalidates_before_and_after_approval(self):
        built, code = self.issued()
        self.tamper(built)
        with self.assertRaisesRegex(store.ApprovalError, "changed"):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)
        self.assertEqual(self.pkg_status(built), "invalidated")

        self.write_answers([{"id": "why", "question": "Why us?", "category": "motivation", "status": "proposed",
                             "answer": "Roadmap.", "source": "profile"}])
        built2, code2 = self.issued()
        store.approve(self.conn, built2["package_id"], built2["version"], code2, {"visa": "Yes"}, now=T0)
        self.tamper(built2, "answers.json", b'{"answers": []}')
        self.assertFalse(store.recheck(self.conn, built2["package_id"], built2["version"], now=T0)["ok"])
        self.assertEqual(self.pkg_status(built2), "invalidated")

    def test_declarations_require_user_answers(self):
        built, code = self.issued()
        for answers in ({}, {"visa": "   "}, None):
            with self.assertRaisesRegex(store.ApprovalError, "your own answer"):
                store.approve(self.conn, built["package_id"], built["version"], code, answers, now=T0)
        self.assertEqual(self.pkg_status(built), "pending_approval")

    def test_needs_input_answer_blocks_approval(self):
        self.write_answers([{"id": "gap", "question": "Years of SAP?", "category": "experience", "status": "needs_input"}])
        built, code = self.issued()
        with self.assertRaisesRegex(store.ApprovalError, "needs_input"):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)

    def test_reject_stops_package(self):
        built, code = self.issued()
        store.reject(self.conn, built["package_id"], built["version"], "Not the right fit", now=T0)
        self.assertEqual(self.pkg_status(built), "rejected")
        with self.assertRaises(store.ApprovalError):
            store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)
        with self.assertRaises(store.ApprovalError):
            store.issue(self.conn, built["package_id"], built["version"], outbox=self.outbox, now=T0)

    def test_no_decision_stays_pending(self):
        built, _ = self.issued()
        store.status(self.conn, now=T0 + timedelta(days=6))
        self.assertEqual(self.pkg_status(built), "pending_approval")

    def test_duplicate_submission_blocked(self):
        built = self.registered()
        self.conn.execute(
            "INSERT INTO submissions (package_id, version, vacancy_key, channel, status, at) VALUES (?,?,?,?,?,?)",
            (built["package_id"], built["version"], built["vacancy_key"], "manual", "submitted", "2026-12-12T10:00:00Z"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO submissions (package_id, version, vacancy_key, channel, status, at) VALUES (?,?,?,?,?,?)",
                (built["package_id"], built["version"], built["vacancy_key"], "manual", "submitted", "2026-12-12T11:00:00Z"))
        with self.assertRaisesRegex(store.ApprovalError, "already submitted"):
            store.register(self.conn, Path(self.build()["path"]), now=T0)


class AuditTests(Workspace):
    def run_flow(self):
        built, code = self.issued()
        store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=T0)
        return built, code

    def test_chain_verifies_and_never_contains_codes(self):
        _, code = self.run_flow()
        self.assertTrue(store.verify_chain(self.conn)["ok"])
        events = [r["event"] for r in self.conn.execute("SELECT event FROM audit ORDER BY seq")]
        self.assertEqual(events, ["prepared", "token_issued", "approved"])
        for row in self.conn.execute("SELECT details FROM audit"):
            self.assertNotIn(code, row["details"])

    def test_edit_delete_and_reorder_are_evident(self):
        self.run_flow()
        self.conn.execute("UPDATE audit SET details='{}' WHERE seq=2")
        self.assertEqual(store.verify_chain(self.conn)["broken_at"], 2)

    def test_deleted_row_is_evident(self):
        self.run_flow()
        self.conn.execute("DELETE FROM audit WHERE seq=2")
        self.assertFalse(store.verify_chain(self.conn)["ok"])

    def test_truncated_head_is_not_detectable_without_backup(self):
        # Documented limitation: tamper-evident, not tamper-proof.
        self.run_flow()
        self.conn.execute("DELETE FROM audit WHERE seq=(SELECT MAX(seq) FROM audit)")
        self.assertTrue(store.verify_chain(self.conn)["ok"])

    def test_backup_and_restore_round_trip(self):
        self.run_flow()
        dest = self.tmp / "backups"
        info = store.backup(self.conn, dest=dest, now=T0)
        self.assertTrue(Path(info["file"]).exists())
        self.conn.execute("UPDATE audit SET event='forged' WHERE seq=1")
        self.assertFalse(store.verify_chain(self.conn)["ok"])
        with self.assertRaisesRegex(store.ApprovalError, "broken"):
            store.backup(self.conn, dest=dest, now=T0)
        self.conn.close()
        out = store.restore(Path(info["file"]), db=self.db, now=T0)
        self.assertTrue(Path(out["previous_copy"]).exists())
        self.conn = store.connect(self.db)
        self.assertTrue(store.verify_chain(self.conn)["ok"])
        self.assertEqual(self.conn.execute("SELECT event FROM audit ORDER BY seq DESC LIMIT 1").fetchone()[0], "restored")

    def test_restore_refuses_bad_checksum(self):
        self.run_flow()
        info = store.backup(self.conn, dest=self.tmp / "backups", now=T0)
        with open(info["file"], "ab") as handle:
            handle.write(b"x")
        with self.assertRaisesRegex(store.ApprovalError, "checksum"):
            store.restore(Path(info["file"]), db=self.tmp / "restored.db", now=T0)

    def test_backup_retention_and_location(self):
        self.run_flow()
        dest = self.tmp / "backups"
        for i in range(4):
            store.backup(self.conn, dest=dest, keep=2, now=T0 + timedelta(minutes=i))
        self.assertEqual(len(list(dest.glob("approvals-*.db"))), 2)
        with self.assertRaisesRegex(store.ApprovalError, "outside the repository"):
            store.backup(self.conn, dest=REPO / "approvals" / "bk", now=T0)


class CliTests(Workspace):
    def run_cli(self, *args):
        proc = subprocess.run([sys.executable, str(REPO / "tools" / "approval_store.py"), "--db", str(self.db), *args],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        return proc

    def test_approve_refuses_without_terminal(self):
        built, code = self.issued()
        self.conn.close()
        proc = self.run_cli("approve", built["package_id"], "--version", str(built["version"]))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("interactive terminal", proc.stderr)
        self.conn = store.connect(self.db)
        self.assertEqual(self.pkg_status(built), "pending_approval")

    def test_cli_output_never_contains_code(self):
        built, code = self.issued()
        self.conn.close()
        outputs = []
        for args in (("status",), ("verify-chain",), ("verify", built["package_id"], "--version", "1"),
                     ("issue", built["package_id"], "--version", "1")):
            proc = self.run_cli(*args)
            outputs.append(proc.stdout + proc.stderr)
        joined = "\n".join(outputs)
        self.assertNotIn(code, joined)
        new_code = Path(json.loads(outputs[-1])["code_file"]).read_text(encoding="ascii").strip()
        self.assertNotIn(new_code, joined)
        self.conn = store.connect(self.db)


class ReviewDataTests(Workspace):
    def test_closed_vacancy_is_never_packaged(self):
        self.write_review({**REVIEW, "verification": {**REVIEW["verification"], "status": "closed"}})
        with self.assertRaisesRegex(app_package.PackageError, "closed"):
            self.build()

    def test_dates_are_never_guessed(self):
        self.write_review({**REVIEW, "deadline": "soon"})
        with self.assertRaisesRegex(app_package.PackageError, "YYYY-MM-DD"):
            self.build()

    def test_fit_score_bounds(self):
        for score in (-1, 101, 80.5, True, "82"):
            with self.subTest(score=score):
                self.write_review({**REVIEW, "fit": {**REVIEW["fit"], "score": score}})
                with self.assertRaises(app_package.PackageError):
                    self.build()

    def test_review_changes_the_hash(self):
        a = self.build()
        self.write_review({**REVIEW, "salary": "AED 40,000/month"})
        b = self.build(applications_dir=self.tmp / "other")
        self.assertNotEqual(a["package_hash"], b["package_hash"])


class ReviewEmailTests(Workspace):
    TO = "review@example.com"

    def render(self, built=None, **kw):
        built = built or self.registered()
        out = self.tmp / "out"
        return built, review_email.render(self.conn, built["package_id"], built["version"], out, to=kw.get("to", self.TO))

    def test_dry_run_contains_every_required_field(self):
        built, info = self.render()
        self.assertFalse(info["sent"])
        text = Path(info["files"]["review.txt"]).read_text(encoding="utf-8")
        for needle in ("Acme Corp", "AI Strategy Manager", "https://careers.acme.example/jobs/123", "Dubai, UAE",
                       "full_time", "Salary: Not stated", "Posted: 2026-12-10", "Deadline: Not stated",
                       "open (checked 2026-12-12T09:00:00Z", "United Arab Emirates", "Sponsorship: Required",
                       "82/100", "AI strategy role matching", "AI transformation ownership", "Fewer years than asked",
                       "Deadline unknown", "Why us?", "Do you need sponsorship?", "Proposed, not final",
                       "cv.pdf", "cover_letter.pdf", built["package_hash"], "Lead   AI adoption.",
                       "does NOT approve anything"):
            self.assertIn(needle, text)

    def test_eml_has_both_pdfs_and_no_code(self):
        built, info = self.render()
        import email
        msg = email.message_from_bytes(Path(info["files"]["review.eml"]).read_bytes())
        self.assertEqual(msg["To"], self.TO)
        self.assertEqual(msg["X-AI-Job-Search-Dry-Run"], "true")
        names = sorted(part.get_filename() for part in msg.walk() if part.get_filename())
        self.assertEqual(names, ["cover_letter.pdf", "cv.pdf"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertIn(review_email.DRY_RUN_CODE, Path(info["files"]["review.txt"]).read_text(encoding="utf-8"))

    def test_html_escapes_third_party_text_and_has_no_remote_content(self):
        (self.inputs / "posting.md").write_text('<script>alert(1)</script><img src="http://x/y.png"> Apply', encoding="utf-8")
        _, info = self.render()
        page = Path(info["files"]["review.html"]).read_text(encoding="utf-8")
        self.assertNotIn("<script", page)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;script&gt;", page)
        hrefs = __import__("re").findall(r'href="([^"]+)"', page)
        self.assertEqual(hrefs, ["https://careers.acme.example/jobs/123"])

    def test_refuses_changed_rejected_or_bad_targets(self):
        built = self.registered()
        self.tamper(built)
        with self.assertRaisesRegex(review_email.ReviewError, "invalidated"):
            self.render(built)
        built = self.registered()
        store.reject(self.conn, built["package_id"], built["version"], now=T0)
        with self.assertRaisesRegex(review_email.ReviewError, "rejected"):
            self.render(built)
        built = self.registered()
        with self.assertRaisesRegex(review_email.ReviewError, "outside the repository"):
            review_email.render(self.conn, built["package_id"], built["version"], REPO / "approvals" / "x", to=self.TO)
        with self.assertRaisesRegex(review_email.ReviewError, "review address"):
            review_email.render(self.conn, built["package_id"], built["version"], self.tmp / "o", to="not-an-address")

    def test_render_is_audited_and_tool_has_no_network_code(self):
        _, info = self.render()
        row = self.conn.execute("SELECT * FROM audit WHERE event='review_rendered'").fetchone()
        self.assertEqual(json.loads(row["details"])["eml_sha256"], info["eml_sha256"])
        self.assertTrue(store.verify_chain(self.conn)["ok"])
        source = (REPO / "tools" / "review_email.py").read_text(encoding="utf-8")
        for forbidden in ("smtplib", "urllib", "http.client", "socket", "requests", "subprocess"):
            self.assertNotIn(f"import {forbidden}", source)


class DraftPreparationTests(Workspace):
    TO = "review@example.com"

    def prepare(self):
        built = self.registered()
        info = review_email.prepare_draft(self.conn, built["package_id"], built["version"], self.tmp / "draft",
                                          to=self.TO, outbox=self.outbox)
        return built, info

    def test_code_only_in_attachment_file(self):
        built, info = self.prepare()
        code_ref = [a for a in info["attachments"] if a["filename"] == review_email.CODE_ATTACHMENT][0]
        code = Path(code_ref["path"]).read_text(encoding="ascii").strip()
        self.assertGreaterEqual(len(code), 43)
        for key in ("body_txt", "body_html"):
            body = Path(info[key]).read_text(encoding="utf-8")
            self.assertNotIn(code, body)
            self.assertIn(review_email.CODE_ATTACHMENT, body)
            self.assertNotIn("DRY RUN", body)
        self.assertNotIn(code, json.dumps(info))
        self.assertEqual(code_ref["sha256"], app_package.sha256_file(Path(code_ref["path"])))
        self.assertEqual(self.pkg_status(built), "pending_approval")
        # the attached code really approves this exact package
        store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes"}, now=None)
        self.assertEqual(self.pkg_status(built), "approved")

    def test_attachments_match_packaged_pdfs(self):
        built, info = self.prepare()
        manifest = json.loads((Path(built["path"]) / "manifest.json").read_text(encoding="ascii"))
        by_name = {a["filename"]: a for a in info["attachments"]}
        self.assertEqual(by_name["cv.pdf"]["sha256"], manifest["files"]["cv.pdf"])
        self.assertEqual(by_name["cover_letter.pdf"]["sha256"], manifest["files"]["cover_letter.pdf"])
        self.assertFalse(info["sent"])

    def test_record_draft_removes_code_file_and_audits(self):
        built, info = self.prepare()
        code_path = Path([a for a in info["attachments"] if a["filename"] == review_email.CODE_ATTACHMENT][0]["path"])
        out = review_email.record_draft(self.conn, built["package_id"], built["version"], "r-123_abc", code_path)
        self.assertTrue(out["local_code_file_removed"])
        self.assertFalse(code_path.exists())
        events = [r["event"] for r in self.conn.execute("SELECT event FROM audit ORDER BY seq")]
        self.assertEqual(events[-2:], ["draft_prepared", "draft_created"])
        self.assertTrue(store.verify_chain(self.conn)["ok"])
        with self.assertRaises(review_email.ReviewError):
            review_email.record_draft(self.conn, built["package_id"], built["version"], "bad id; rm -rf", code_path)

    def test_cli_prepare_draft_never_prints_code(self):
        built = self.registered()
        self.conn.close()
        proc = subprocess.run([sys.executable, str(REPO / "tools" / "review_email.py"), "--db", str(self.db),
                               "prepare-draft", built["package_id"], "--version", "1", "--out", str(self.tmp / "d"),
                               "--to", self.TO], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = json.loads(proc.stdout)
        code_path = Path([a for a in info["attachments"] if a["filename"] == review_email.CODE_ATTACHMENT][0]["path"])
        self.assertEqual(code_path.parent.resolve(), (self.db.parent / "outbox").resolve())
        code = code_path.read_text(encoding="ascii").strip()
        self.assertNotIn(code, proc.stdout + proc.stderr)
        self.conn = store.connect(self.db)


PAGE_CHROME = "Careers home | Search jobs | Sign in. " * 8


def page(text, outcome="fetched", status=200, detail=""):
    return lambda url: {"outcome": outcome, "http_status": status, "text": text, "detail": detail}


OPEN_PAGE = page(PAGE_CHROME + " AI Strategy Manager. Lead AI adoption. " + PAGE_CHROME)


class HandoffTests(Workspace):
    def approved(self):
        # handoff.check reads the real clock, so issue and approve on it too; T0 would expire after the 7-day TTL.
        built, code = self.issued(now=None)
        store.approve(self.conn, built["package_id"], built["version"], code, {"visa": "Yes, sponsorship needed"}, now=None)
        return built

    def check(self, built, fetcher=OPEN_PAGE, tracker=None, out=None):
        return handoff.check(self.conn, built["package_id"], built["version"], out or self.tmp / "handoff",
                             tracker=tracker or self.tmp / "no-tracker.csv", fetcher=fetcher)

    def test_open_vacancy_hands_off_with_private_summary(self):
        built = self.approved()
        out = self.check(built)
        self.assertEqual((out["result"], out["status"], out["submitted"]), ("open", "handed_off", False))
        summary = Path(out["handoff_file"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(summary).st_mode), 0o600)
        text = summary.read_text(encoding="utf-8")
        for needle in ("https://careers.acme.example/jobs/123", "cv.pdf", "cover_letter.pdf",
                       "Yes, sponsorship needed", "Because of the AI roadmap.", "Stop instead of improvising"):
            self.assertIn(needle, text)
        self.assertEqual(self.pkg_status(built), "handed_off")

    def test_stops_on_closed_changed_unreachable_or_unverifiable(self):
        cases = {
            "closed": page(PAGE_CHROME + " AI Strategy Manager. Lead AI adoption. No longer accepting applications."),
            "changed": page(PAGE_CHROME + " AI Strategy Manager. Lead GenAI adoption. " + PAGE_CHROME),
            "cannot_verify": page("Loading..."),
        }
        for label, fetcher in list(cases.items()) + [
            ("closed", page("", "closed", 404, "HTTP 404")),
            ("unreachable", page("", "unreachable", None, "fetch failed")),
            ("cannot_verify", page("", "cannot_verify", None, "robots.txt does not permit automated access")),
        ]:
            with self.subTest(label=label):
                built = self.approved()
                with self.assertRaisesRegex(handoff.HandoffError, label):
                    self.check(built, fetcher)
                self.assertEqual(self.pkg_status(built), "approved")
                last = self.conn.execute("SELECT event FROM audit ORDER BY seq DESC LIMIT 1").fetchone()[0]
                self.assertEqual(last, "handoff_stopped")

    def test_requires_intact_approved_package(self):
        built, _ = self.issued()
        with self.assertRaisesRegex(handoff.HandoffError, "only an approved package"):
            self.check(built)
        built = self.approved()
        self.tamper(built)
        with self.assertRaisesRegex(handoff.HandoffError, "changed after approval"):
            self.check(built)
        self.assertEqual(self.pkg_status(built), "invalidated")

    def test_tracker_duplicate_blocks(self):
        built = self.approved()
        tracker = self.tmp / "tracker.csv"
        tracker.write_text("date,company,role,status\n2026-11-01,ACME corp,AI strategy manager,applied\n", encoding="utf-8")
        with self.assertRaisesRegex(handoff.HandoffError, "already has this application"):
            self.check(built, tracker=tracker)
        tracker.write_text("date,company,role,status\n2026-11-01,Acme Corp,AI Strategy Manager,drafted\n", encoding="utf-8")
        self.assertEqual(self.check(built, tracker=tracker)["result"], "open")

    def test_out_inside_repo_refused_before_fetch(self):
        built = self.approved()
        calls = []
        with self.assertRaisesRegex(handoff.HandoffError, "outside the repository"):
            self.check(built, lambda url: calls.append(url), out=REPO / "approvals" / "h")
        self.assertEqual(calls, [])

    def test_record_submitted_once_with_reference(self):
        built = self.approved()
        self.check(built)
        out = handoff.record_submitted(self.conn, built["package_id"], built["version"], "REF-2026-001")
        self.assertEqual((out["status"], out["reference"], out["recorded_after_handoff_expiry"]),
                         ("submitted", "REF-2026-001", False))
        with self.assertRaisesRegex(handoff.HandoffError, "not handed off"):
            handoff.record_submitted(self.conn, built["package_id"], built["version"], "again")
        with self.assertRaisesRegex(store.ApprovalError, "already submitted"):
            store.register(self.conn, Path(self.build()["path"]))
        events = [r[0] for r in self.conn.execute("SELECT event FROM audit ORDER BY seq")]
        self.assertEqual(events[-2:], ["handoff_ready", "submitted"])
        self.assertTrue(store.verify_chain(self.conn)["ok"])

    def test_late_record_is_flagged(self):
        built = self.approved()
        self.check(built)
        out = handoff.record_submitted(self.conn, built["package_id"], built["version"],
                                       now=datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertTrue(out["recorded_after_handoff_expiry"])

    def test_record_failed_returns_to_approved_and_needs_new_check(self):
        built = self.approved()
        self.check(built)
        out = handoff.record_failed(self.conn, built["package_id"], built["version"], "Portal error on upload")
        self.assertEqual(out["status"], "approved")
        with self.assertRaisesRegex(handoff.HandoffError, "not handed off"):
            handoff.record_submitted(self.conn, built["package_id"], built["version"])
        self.assertEqual(self.check(built)["status"], "handed_off")

    def test_attest_open_only_after_unverifiable_check(self):
        built = self.approved()
        with self.assertRaisesRegex(handoff.HandoffError, "run check first"):
            handoff.attest_open(self.conn, built["package_id"], built["version"], self.tmp / "h",
                                tracker=self.tmp / "none.csv", confirm="attest")
        with self.assertRaises(handoff.HandoffError):
            self.check(built, page("", "closed", 404, "HTTP 404"))
        with self.assertRaisesRegex(handoff.HandoffError, "cannot be attested"):
            handoff.attest_open(self.conn, built["package_id"], built["version"], self.tmp / "h",
                                tracker=self.tmp / "none.csv", confirm="attest")
        with self.assertRaises(handoff.HandoffError):
            self.check(built, page("Loading..."))
        out = handoff.attest_open(self.conn, built["package_id"], built["version"], self.tmp / "h",
                                  tracker=self.tmp / "none.csv", confirm="attest")
        self.assertEqual(out["status"], "handed_off")

    def test_attest_open_cli_refuses_without_terminal(self):
        built = self.approved()
        with self.assertRaises(handoff.HandoffError):
            self.check(built, page("Loading..."))
        self.conn.close()
        proc = subprocess.run([sys.executable, str(REPO / "tools" / "handoff.py"), "--db", str(self.db),
                               "--tracker", str(self.tmp / "none.csv"), "attest-open", built["package_id"],
                               "--version", "1", "--out", str(self.tmp / "h")],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("interactive terminal", proc.stderr)
        self.conn = store.connect(self.db)

    def test_compare_is_reflow_and_markdown_insensitive(self):
        posting = "## Senior AI Strategy Manager\n- Lead the **AI adoption** programme across the bank's retail units\n"
        live = PAGE_CHROME + "Senior AI Strategy Manager Lead the AI adoption\nprogramme across the bank\u2019s retail units"
        self.assertEqual(handoff.compare(posting, live)[0], "open")

    def test_compare_ignores_the_archive_header_only(self):
        body = "Own two or three sponsored initiatives at a time from problem definition to a dated outcome\n"
        posting = ("# Strategy & Operations, Office of the CPTO - ai71\n\n"
                   "Source: https://job-boards.example.com/acme/jobs/1\nArchived: 2026-12-12\n\n" + body
                   + "\n## posting_guard\nposting_guard: clean (3 checks)\n")
        live = PAGE_CHROME + body
        self.assertEqual(handoff.compare(posting, live)[0], "open")
        # posting text after the header is still compared strictly
        changed = posting.replace("two or three", "four or five")
        self.assertEqual(handoff.compare(changed, live)[0], "cannot_verify")
        extra = posting.replace(body, body + "Run the weekly leadership meeting and the monthly business review\n")
        self.assertEqual(handoff.compare(extra, live)[0], "changed")

    def test_handoff_tool_cannot_submit(self):
        source = (REPO / "tools" / "handoff.py").read_text(encoding="utf-8")
        for forbidden in ("import smtplib", "import urllib", "import requests", "import socket", "send_message",
                          "--data", "POST"):
            self.assertNotIn(forbidden, source)


class HandoffFetchParsingTests(unittest.TestCase):
    """handoff.fetch() reads tools/fetch_page.py's output contract; subprocess is stubbed (no network)."""

    def run_with(self, returncode, stdout):
        from unittest import mock
        fake = subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")
        with mock.patch.object(handoff.subprocess, "run", return_value=fake) as run:
            result = handoff.fetch("https://careers.example.com/jobs/1")
        argv = run.call_args.args[0]
        self.assertEqual(Path(argv[1]).name, "fetch_page.py")
        self.assertIn("--text", argv)
        return result

    def test_outcomes(self):
        ok = self.run_with(0, "ALLOWED - robots.txt permits this path\nHTTP 200 size=10 saved=/tmp/x\n--- text ---\nHello job")
        self.assertEqual((ok["outcome"], ok["http_status"]), ("fetched", 200))
        self.assertIn("Hello job", ok["text"])
        self.assertEqual(self.run_with(1, "DISALLOWED for *\n")["outcome"], "cannot_verify")
        self.assertEqual(self.run_with(0, "ALLOWED\nHTTP 410 size=1 saved=/tmp/x\n")["outcome"], "closed")
        self.assertEqual(self.run_with(0, "ALLOWED\nHTTP 403 size=1 saved=/tmp/x\n")["outcome"], "unreachable")
        self.assertEqual(self.run_with(2, "")["outcome"], "unreachable")


class FitScoreTests(Workspace):
    """/package's fit score is the latest evaluation, never a stale copy."""

    def tracker(self, rating, company="ACME corp", role="ai strategy manager"):
        path = self.tmp / "job_search_tracker.csv"
        path.write_text("date,company,role,status,fit_rating,notes\n"
                        f"2026-12-01,{company},{role},drafted,{rating},redrafted\n", encoding="utf-8")
        return path

    def with_fit(self, score, verdict):
        self.write_review({**REVIEW, "fit": {**REVIEW["fit"], "score": score, "verdict": verdict}})

    def test_matching_tracker_score_builds(self):
        self.assertEqual(self.build(tracker=self.tracker(82))["version"], 1)

    def test_stale_score_is_refused(self):
        tracker = self.tracker(74)
        with self.assertRaisesRegex(app_package.PackageError, "82 but the latest evaluation in job_search_tracker.csv is 74"):
            self.build(tracker=tracker)
        self.assertFalse((self.apps / "acme_corp_ai_strategy_manager" / "package" / "v1").exists())

    def test_no_tracker_row_or_rating_skips_the_check(self):
        self.assertEqual(self.build(tracker=self.tmp / "missing.csv")["version"], 1)
        self.assertEqual(self.build(tracker=self.tracker(82, company="Other Co"))["version"], 2)
        self.assertEqual(self.build(tracker=self.tracker(""))["version"], 3)

    def test_last_matching_row_wins(self):
        path = self.tmp / "job_search_tracker.csv"
        path.write_text("date,company,role,status,fit_rating\n2026-11-01,Acme Corp,AI Strategy Manager,drafted,60\n"
                        "2026-12-01,Acme Corp,AI Strategy Manager,drafted,82\n", encoding="utf-8")
        self.assertEqual(app_package.latest_fit_rating(path, "Acme Corp", "AI Strategy Manager"), 82)

    def test_verdict_must_name_the_scores_band(self):
        self.with_fit(74, "strong fit")
        with self.assertRaisesRegex(app_package.PackageError, "does not match score 74, which is 'Good Fit'"):
            self.build()
        for score, verdict in ((75, "strong fit (on the threshold)"), (74, "Good Fit"), (74, None)):
            with self.subTest(score=score, verdict=verdict):
                self.with_fit(score, verdict)
                self.build()

    def test_cli_reads_the_tracker(self):
        tracker = self.tracker(74)
        argv = ["build", "--company", "Acme Corp", "--role", "AI Strategy Manager",
                "--vacancy-url", "https://careers.acme.example/jobs/123",
                "--posting", str(self.inputs / "posting.md"), "--cv", str(self.inputs / "cv.pdf"),
                "--cover", str(self.inputs / "cover.pdf"), "--answers", str(self.inputs / "answers.json"),
                "--declarations", str(self.inputs / "declarations.json"), "--review", str(self.inputs / "review.json"),
                "--tracker", str(tracker)]
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(app_package.main(argv), 1)
        self.assertIn("latest evaluation", err.getvalue())

    def test_package_command_names_the_tracker_as_the_source(self):
        text = (REPO / ".claude" / "commands" / "package.md").read_text(encoding="utf-8")
        self.assertIn("never copy `fit` from a previous `package/v<N>/review.json`", text)
        self.assertIn("`fit_rating`", text)


class SubmissionStatusTests(HandoffTests):
    """/outcome's gate: approved or prepared is never read as submitted."""

    def status(self, company="Acme Corp", role="AI Strategy Manager"):
        return handoff.submission_status(self.db, company, role)

    def test_missing_database_is_no_package_and_is_not_created(self):
        missing = self.tmp / "nowhere" / "approvals.db"
        out = handoff.submission_status(missing, "Acme Corp", "AI Strategy Manager")
        self.assertEqual(out["state"], "no_package")
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_other_vacancy_is_no_package(self):
        self.registered()
        self.assertEqual(self.status("Other Co", "AI Strategy Manager")["state"], "no_package")
        self.assertEqual(self.status("Acme Corp", "Data Engineer")["state"], "no_package")

    def test_prepared_and_approved_are_not_submitted(self):
        built = self.registered()
        out = self.status("ACME corp", "ai strategy  manager")
        self.assertEqual((out["state"], out["package_status"], out["package_id"]),
                         ("not_submitted", "prepared", built["package_id"]))
        built = self.approved()
        out = self.status()
        self.assertEqual((out["state"], out["package_status"], out["version"]),
                         ("not_submitted", "approved", built["version"]))
        self.check(built)
        self.assertEqual(self.status()["package_status"], "handed_off")
        self.assertEqual(self.status()["state"], "not_submitted")

    def test_recorded_submission_is_submitted(self):
        built = self.approved()
        self.check(built)
        handoff.record_submitted(self.conn, built["package_id"], built["version"], "REF-9")
        out = self.status()
        self.assertEqual((out["state"], out["reference"], out["package_status"]), ("submitted", "REF-9", "submitted"))
        self.assertTrue(out["submitted_at"])

    def test_failed_submission_is_not_submitted(self):
        built = self.approved()
        self.check(built)
        handoff.record_failed(self.conn, built["package_id"], built["version"], "portal error")
        self.assertEqual(self.status()["state"], "not_submitted")

    def test_lookup_is_read_only(self):
        self.registered()
        before = self.conn.execute("SELECT max(seq) FROM audit").fetchone()[0]
        mtime = self.db.stat().st_mtime_ns
        self.status()
        self.assertEqual(self.conn.execute("SELECT max(seq) FROM audit").fetchone()[0], before)
        self.assertEqual(self.db.stat().st_mtime_ns, mtime)

    def test_blank_company_or_role_refused(self):
        with self.assertRaisesRegex(handoff.HandoffError, "required"):
            self.status(" ", "AI Strategy Manager")

    def test_cli(self):
        self.registered()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = handoff.main(["--db", str(self.db), "submission-status", "--company", "Acme Corp",
                               "--role", "AI Strategy Manager"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["state"], "not_submitted")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = handoff.main(["--db", str(self.db), "submission-status", "--company", "", "--role", "x"])
        self.assertEqual(rc, 1)
        self.assertIn("HANDOFF_ERROR", err.getvalue())


class WorkflowBoundaryTests(unittest.TestCase):
    """Refinement 6: existing workflows and portal policy are preserved."""

    def test_linkedin_portal_stays_disabled(self):
        skill = REPO / ".agents" / "skills" / "linkedin-search" / "SKILL.md"
        if skill.exists():
            self.assertRegex(skill.read_text(encoding="utf-8"), r"(?m)^enabled: false\b")

    def test_no_naukrigulf_portal(self):
        skills = REPO / ".agents" / "skills"
        names = [p.name.lower() for p in skills.iterdir()] if skills.exists() else []
        self.assertFalse([n for n in names if "naukri" in n])

    def test_approve_command_forbids_agent_approval(self):
        text = (REPO / ".claude" / "commands" / "approve.md").read_text(encoding="utf-8")
        self.assertIn("must never perform an approval", text)
        self.assertIn("Never run the `approve` subcommand yourself", text)
        self.assertIn("Never read, print or search for an approval code", text)

    def test_new_commands_send_and_submit_nothing(self):
        for name in ("package", "approve", "reject", "handoff"):
            text = (REPO / ".claude" / "commands" / f"{name}.md").read_text(encoding="utf-8")
            self.assertNotIn("mcp__claude_ai_Gmail", text, name)
            self.assertNotIn("send_message", text, name)

    def test_existing_commands_do_not_reference_approval_tools(self):
        for name in ("apply", "rank", "outcome", "gmail-sync"):
            text = (REPO / ".claude" / "commands" / f"{name}.md").read_text(encoding="utf-8")
            self.assertNotIn("approval_store", text, name)

    def test_outcome_gates_drafted_rows_on_recorded_submission(self):
        text = (REPO / ".claude" / "commands" / "outcome.md").read_text(encoding="utf-8")
        self.assertIn("python3 tools/handoff.py submission-status", text)
        self.assertIn("Approved is not submitted", text)
        self.assertIn("is not the answer", text)
        self.assertIn("leave the row `drafted`", text)
        self.assertNotIn("record-submitted <", text)

    def test_approvals_state_is_gitignored(self):
        proc = subprocess.run(["git", "check-ignore", "-q", "approvals/approvals.db"], cwd=REPO)
        self.assertEqual(proc.returncode, 0)
        proc = subprocess.run(["git", "check-ignore", "-q", "documents/applications/x_y/package/v1/cv.pdf"], cwd=REPO)
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
