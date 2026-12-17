"""Offline tests for dashboard Phases 4 and 5: the application workspace and application management.

Synthetic "Acme Corp" workspace only. The package is moved through its states by
the real engine functions (never by the dashboard), and each state must show the
right journey step and next action. Both areas are read-only.
"""

import os
import re
import shutil
import sqlite3
import stat
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import approval_store as store  # noqa: E402
import handoff  # noqa: E402
from dashboard import progress, views  # noqa: E402
from tests.test_dashboard import PDF, SyntheticWorkspace  # noqa: E402
from tests.test_dashboard_phase3 import Phase3Server  # noqa: E402

TODAY = date(2026, 3, 10)
HEADER = ("date,company,sector,role,role_type,channel,status,contact_person,fit_rating,notes,cv_file,"
          "cover_letter_file,source,deadline\n")
POSTING = "AI Strategy Manager\n\nLead AI adoption across the business.\n"


def current(pkg):
    return [s["label"] for s in pkg["journey"] if s["state"] == "current"]


def states(pkg):
    return {s["label"]: s["state"] for s in pkg["journey"]}


class WorkspaceTests(SyntheticWorkspace):
    def setUp(self):
        super().setUp()
        # The handoff check refuses a vacancy the tracker already shows as applied, so start it as drafted.
        self.tracker("drafted")
        self.pid = self.built["package_id"]

    def tracker(self, status):
        (self.root / "job_search_tracker.csv").write_text(
            HEADER + f"2026-01-02,Acme Corp,AI,AI Strategy Manager,,online,{status},Secret Person,78,private note,,,"
            "https://careers.acme.example/jobs/1,\n", encoding="utf-8")

    def engine(self, fn, *args, **kwargs):
        conn = store.connect(self.db)
        try:
            return fn(conn, self.pid, 1, *args, **kwargs)
        finally:
            conn.close()

    def approve(self):
        code = next(self.outbox.glob("*.code")).read_text(encoding="ascii").strip()
        self.engine(store.approve, code, {})

    def hand_off(self):
        out = self.root.parent / (self.root.name + "-handoff")
        self.addCleanup(shutil.rmtree, out, True)
        page = {"outcome": "fetched", "http_status": 200, "text": POSTING + "Careers at Acme Corp. Read about our teams and offices. " * 20,
                "detail": ""}
        self.engine(handoff.check, out, tracker=self.root / "job_search_tracker.csv", fetcher=lambda url: page)

    def pkg(self):
        return self.ws.package(self.pid, 1)

    def test_full_journey_through_the_real_engine(self):
        p = self.pkg()
        self.assertEqual(current(p), ["Approval pending"])
        self.assertEqual(p["next"]["command"], f"python3 tools/approval_store.py approve {self.pid} --version 1")
        self.assertEqual(p["next"]["where"], "in your own terminal")

        self.approve()
        p = self.pkg()
        self.assertEqual(current(p), ["Approved"])
        self.assertEqual(states(p)["Submitted"], "todo")
        self.assertIsNone(p["approve_command"])
        self.assertEqual(p["next"]["command"], f"/handoff {self.pid} 1")
        html = views.package_detail(p)
        self.assertIn("Approved is not submitted.", html)
        self.assertIn("<dt>Submission</dt><dd>not submitted</dd>", html)

        self.hand_off()
        p = self.pkg()
        self.assertEqual(current(p), ["Ready for manual handoff"])
        self.assertIn("Not submitted yet", p["next"]["text"])
        self.assertIn("only after you have really submitted it", p["next"]["where"])
        self.assertIn("Approved is not submitted.", views.package_detail(p))

        self.engine(handoff.record_submitted, "REF-1")
        p = self.pkg()
        self.assertEqual(current(p), ["Outcome pending"])
        self.assertEqual(states(p)["Submitted"], "done")
        html = views.package_detail(p)
        self.assertNotIn("Approved is not submitted.", html)
        self.assertIn("recorded as submitted by you", html)

        # tracker not yet moved on: the application page says so
        [row] = self.ws.pipeline()["rows"]
        self.assertEqual(row["next"]["command"], "/outcome Acme Corp AI Strategy Manager")
        self.assertIn("still says drafted", row["next"]["text"])

        self.tracker("rejected")
        p = self.pkg()
        self.assertEqual(p["journey"][-1], {"label": "Outcome recorded: rejected", "state": "done"})
        self.assertIsNone(p["next"]["command"])

    def test_failed_submission_returns_to_approved_and_says_so(self):
        self.approve()
        self.hand_off()
        self.engine(handoff.record_failed, "portal error")
        p = self.pkg()
        self.assertEqual(current(p), ["Approved"])
        self.assertIn("recorded as failed", p["next"]["text"])
        self.assertIn("not submitted", views.package_detail(p))

    def test_already_applied_in_the_tracker_warns_against_a_second_submission(self):
        self.approve()
        self.tracker("applied")
        p = self.pkg()
        self.assertIn("Do not submit it again", p["next"]["text"])
        self.assertNotIn("/handoff", p["next"]["command"])

    def test_expired_code_and_expired_handoff(self):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE approvals SET expires_at='2026-01-06T00:00:00Z'")
        conn.commit()
        conn.close()
        p = self.pkg()
        self.assertEqual((p["recorded_status"], p["status"]), ("pending_approval", "approval_expired"))
        self.assertEqual(current(p), ["Awaiting review"])
        self.assertIsNone(p["approve_command"])
        p["status"], p["handoff_expires_at"] = "handed_off", "2026-01-06T00:00:00Z"
        self.assertIn("expired", progress.package_next(p, datetime.now(timezone.utc))["text"])

    def test_tampered_package_fails_closed(self):
        cv = Path(self.built["path"]) / "cv.pdf"
        os.chmod(cv, stat.S_IRUSR | stat.S_IWUSR)
        cv.write_bytes(PDF + b"edited")
        p = self.pkg()
        self.assertEqual(states(p)["Package verified"], "failed")
        self.assertIsNone(p["approve_command"])
        self.assertIsNone(p["review"])
        self.assertEqual(p["documents"], [])
        self.assertTrue(p["next"]["command"].startswith("/package "))
        self.assertNotIn("approval_store.py approve", views.package_detail(p))

    def test_rejected_and_superseded_stop(self):
        self.engine(store.reject, "no")
        p = self.pkg()
        self.assertEqual([s["label"] for s in p["journey"] if s["state"] == "stopped"], ["Approval pending"])
        self.assertIsNone(p["next"]["command"])
        self.assertIsNone(progress.package_next({**p, "status": "superseded"}, datetime.now(timezone.utc))["command"])

    def test_unanswered_form_questions_block_the_approve_step(self):
        p = {**self.pkg(), "needs_input": 2}
        step = progress.package_next(p, datetime.now(timezone.utc))
        self.assertIn("2 form answer(s)", step["text"])
        self.assertNotIn("approve ", step["command"])

    def test_workspace_shows_facts_and_names_but_no_content_code_or_button(self):
        code = next(self.outbox.glob("*.code")).read_text(encoding="ascii").strip()
        conn = sqlite3.connect(self.db)
        verifier = conn.execute("SELECT verifier FROM approvals").fetchone()[0]
        conn.close()
        p = self.pkg()
        html = views.package_detail(p)
        for shown in ("Testville", "78 / 100", "Synthetic.", "employer careers page", "cv.pdf", "Cover letter", "PDF",
                      "token_issued"):
            self.assertIn(shown, html)
        for hidden in (code, verifier, "Lead AI adoption", str(self.root), "Secret Person", "private note",
                       "<form", "<button", "<iframe", "<embed", "<object", "/cv.pdf\""):
            self.assertNotIn(hidden, html)
        self.assertNotIn("work_authorization", p["review"])

    def test_hostile_company_cannot_shape_a_command(self):
        self.assertEqual(progress.command_name('Acme"; rm -rf ~ `x` $(y)\n/approve'), "Acme rm -rf x y approve")


class ApplicationTests(unittest.TestCase):
    """Dates are fixed, so nothing here depends on the clock."""

    def info(self, status="applied", notes="", outcome="", when="2026-03-01", events=()):
        import report_data
        row = {"company": "Acme Corp", "role": "AI Lead", "status": status, "date": when, "notes": notes}
        parsed = progress.parse_outcome(outcome, report_data.stages_section(outcome))
        info = progress.application(row, parsed, list(events), TODAY)
        return info, progress.application_next(row, info, None)

    def test_days_since_uses_the_latest_recorded_past_date(self):
        self.assertEqual(self.info()[0]["days_since"], 9)
        self.assertEqual(self.info(notes="followed up 2026-03-08")[0]["days_since"], 2)
        self.assertEqual(self.info(notes="call planned 2026-04-01")[0]["days_since"], 9)  # future dates are not activity
        event = {"at": "2026-03-09T12:00:00Z", "event": "expired", "version": 1}
        self.assertEqual(self.info(events=[event])[0]["days_since"], 9)  # a code expiring is not activity

    def test_missing_or_unparseable_dates_are_never_guessed(self):
        for bad in ("", "March", "2026-02-31", "2026-3-1"):
            info, _ = self.info(when=bad)
            self.assertIsNone(info["last_activity"], bad)
            self.assertIsNone(info["days_since"], bad)
            self.assertEqual(info["history"], [], bad)
        self.assertIn("no date recorded", views.activity(self.info(when="")[0]))

    def test_follow_up_is_due_only_from_an_explicit_date(self):
        info, step = self.info(when="2026-01-01")  # 68 quiet days, but nothing recorded as due
        self.assertEqual((info["follow_ups"], info["follow_up_due"]), ([], False))
        self.assertEqual(step["command"], "/outcome Acme Corp AI Lead")
        for note in ("follow up on 2026-03-10", "Follow-up due 2026-03-09", "followup by 2026-03-10"):
            info, step = self.info(notes=note)
            self.assertTrue(info["follow_up_due"], note)
            self.assertEqual(step["command"], "/outcome followup Acme Corp")
        self.assertFalse(self.info(notes="follow up on 2026-03-22")[0]["follow_up_due"])
        done = self.info(notes="follow up on 2026-03-05; followed up 2026-03-06")[0]
        self.assertEqual(done["follow_ups"], [])
        for status in ("drafted", "rejected", "no response"):
            self.assertFalse(self.info(status=status, notes="follow up on 2026-03-01")[0]["follow_up_due"], status)

    def test_interview_milestones_and_planned_rounds(self):
        outcome = ("# Outcome\n\n**Status:** in_progress\n\n## Interview stages reached\n- [x] Phone screen (2026-03-05)\n"
                   "- [ ] Technical interview (2026-03-15)\n- [ ] Final round\n\n## Notes\n- [x] Offer (2026-03-09)\n")
        info, step = self.info(status="interview", outcome=outcome)
        self.assertEqual([(m["label"], m["reached"]) for m in info["milestones"]],
                         [("Phone screen", True), ("Technical interview", False)])
        self.assertEqual(info["days_since"], 5)
        self.assertEqual(step["command"], "/interview Acme Corp AI Lead")
        self.assertIn("2026-03-15", step["text"])

    def test_closed_applications_need_nothing(self):
        for status in ("rejected", "no response", "offer declined", "withdrawn", "hired"):
            info, step = self.info(status=status)
            self.assertTrue(info["closed"], status)
            self.assertIsNone(step["command"], status)

    def test_resolution_comes_from_outcome_md(self):
        info, _ = self.info(status="rejected", outcome="**Status:** rejected\n\n**Date resolved:** 2026-03-07\n")
        self.assertEqual(info["last_activity"], date(2026, 3, 7))
        self.assertEqual(info["history"][-1]["text"], "Resolved: rejected")


class PhasePagesTests(Phase3Server):
    def test_pages_over_http_are_read_only_and_private(self):
        path = self.root / "job_search_tracker.csv"
        soon = (date.today() - timedelta(days=1)).isoformat()
        path.write_text(path.read_text(encoding="utf-8").replace("applied,,78,synthetic",
                                                                 f"applied,Secret Person,78,private text follow up on {soon}"),
                        encoding="utf-8")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        cookie = self.session()
        listing = self.body(self.get("/pipeline", cookie=cookie))
        ids = re.findall(r'href="/pipeline/(app_[0-9a-f]{12})"', listing)
        self.assertEqual(len(set(ids)), 3)
        self.assertIn(soon, listing)
        for rid in set(ids):
            resp = self.get(f"/pipeline/{rid}", cookie=cookie)
            self.assertEqual(self.status(resp), 200)
            body = self.body(resp)
            for hidden in ("Secret Person", "private text", "<form", "<script"):
                self.assertNotIn(hidden, body)
        detail = self.body(self.get(f"/packages/{self.built['package_id']}/1", cookie=cookie))
        self.assertIn("Next action", detail)
        self.assertNotIn("<form", detail)
        for bad in ("/pipeline/app_000000000000", "/pipeline/app_x", "/pipeline/../x",
                    f"/packages/{self.built['package_id']}/1/cv.pdf"):
            self.assertEqual(self.status(self.get(bad, cookie=cookie)), 404, bad)
        self.assertEqual(self.status(self.get(f"/pipeline/{ids[0]}")), 403)
        token = self.csrf(cookie)
        for target in (f"/pipeline/{ids[0]}", f"/packages/{self.built['package_id']}/1"):
            self.assertEqual(self.status(self.post(target, {"csrf": token}, cookie=cookie)), 404)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()
