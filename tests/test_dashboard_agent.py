"""Phase 4 dashboard: the deterministic job-search agent (dashboard/agent.py).

Synthetic jobs and candidate only. No network beyond 127.0.0.1, no LLM, no file writes:
an approved action is a simulated, in-memory result.
"""

import hashlib
import re
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

from dashboard import agent  # noqa: E402
from tests.test_dashboard_phase3 import Phase3Server  # noqa: E402


class AgentLogicTests(unittest.TestCase):
    def test_form_filters_give_a_ranked_run(self):
        run = agent.run("AI strategy roles", location="Dubai", employment_type="Full-time")
        self.assertEqual((run["location"], run["employment_type"]), ("Dubai", "Full-time"))
        self.assertTrue(run["results"])
        self.assertTrue(all(r["job"]["location"] == "Dubai" for r in run["results"]))
        scores = [r["score"] for r in run["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual([s for s, *_ in run["log"]],
                         ["Understand goal", "Plan", "Retrieve jobs", "Evaluate", "Rank and propose"])

    def test_any_location_is_unrestricted_whatever_the_goal_names(self):
        run = agent.run("AI roles in Dubai or Abu Dhabi, full-time")
        self.assertEqual((run["location"], run["employment_type"]), ("", ""))
        self.assertEqual({r["job"]["location"] for r in run["results"]}, {"Dubai", "Abu Dhabi", "Remote", "Riyadh"})
        self.assertEqual(run["parsed"]["locations"], ["Abu Dhabi", "Dubai"])
        self.assertIn("location=Any location", run["log"][2][2])
        self.assertNotIn("Abu Dhabi", run["log"][2][2])

    def test_every_location_choice_is_the_one_searched(self):
        for loc in agent.LOCATIONS:
            run = agent.run("AI roles in Abu Dhabi", location=loc)
            self.assertEqual({r["job"]["location"] for r in run["results"]}, {loc})
            self.assertIn(f"location={loc};", run["log"][2][2])

    def test_priorities_and_exclusions_are_parsed_separately(self):
        for goal, keywords, exclusions in (
            ("Prioritise AI strategy. Exclude pure sales roles, contract and Riyadh.",
             ["ai", "strategy"], ["sales", "contract", "riyadh"]),
            ("No sales or engineering but AI governance in Dubai", ["ai", "governance"], ["sales", "engineering"]),
            ("I don\u2019t want sales roles, I want AI strategy", ["ai", "strategy"], ["sales"]),
            ("AI strategy, not sales, in Dubai", ["ai", "strategy"], ["sales"]),
            ("Priorities: AI strategy Exclusions: sales; consulting", ["ai", "strategy"], ["sales", "consulting"]),
            ("AI strategy. Exclude sales-only roles and jobs requiring Arabic", ["ai", "strategy"], ["sales", "arabic"]),
            ("AI strategy, not Riyadh, only Dubai", ["ai", "strategy"], ["riyadh"]),
            ("I do not want to be shown sales jobs", [], ["sales"]),
            ("AI strategy, not limited to Dubai", ["ai", "strategy"], []),
            ("AI strategy. Exclusions: none", ["ai", "strategy"], []),
            ("AI strategy roles; sales is a deal-breaker", ["ai", "strategy"], ["sales"]),
            ("AI strategy, sales is a deal-breaker", ["ai", "strategy"], ["sales"]),
            ("Sales, contract and Arabic are deal-breakers", [], ["sales", "contract", "arabic"]),
            ("AI strategy. Deal-breakers: sales, Arabic", ["ai", "strategy"], ["sales", "arabic"]),
            ("Sales is not a deal-breaker, AI strategy roles", ["sales", "ai", "strategy"], []),
            ("Anything but engineering roles", [], ["engineering"]),
            ("AI strategy. I refuse to work in sales", ["ai", "strategy"], ["sales"]),
            ("AI strategy and outside sales", ["ai", "strategy", "outside", "sales"], []),
        ):
            with self.subTest(goal=goal):
                parsed = agent.parse_goal(goal)
                self.assertEqual((parsed["keywords"], parsed["exclusions"]), (keywords, exclusions))
        self.assertEqual(agent.parse_goal("AI roles, not in Riyadh, no contract")["locations"], [])

    def test_an_excluded_country_covers_its_cities(self):
        for goal, gone in (("AI roles, nothing in Saudi Arabia", {"j04", "j06"}),
                           ("AI roles outside the UAE", {"j01", "j03", "j05", "j07", "j09", "j10"})):
            with self.subTest(goal=goal):
                run = agent.run(goal)
                self.assertFalse({r["job"]["id"] for r in run["results"]} & gone)
                self.assertTrue(all(x["enforced"] for x in run["exclusions"]))

    def test_exclusions_are_enforced_and_counted(self):
        run = agent.run("AI roles. Exclude sales, engineering, contract, Riyadh and visa sponsorship")
        ids = {r["job"]["id"] for r in run["results"]}
        self.assertFalse(ids & {"j04", "j06", "j08", "j10"})
        self.assertTrue({"j01", "j02", "j03", "j05", "j09"} <= ids)
        self.assertEqual({x["term"]: (x["enforced"], x["removed"]) for x in run["exclusions"]},
                         {"sales": (True, 1), "engineering": (True, 1), "contract": (True, 2),
                          "riyadh": (True, 2), "visa sponsorship": (False, 0)})
        self.assertEqual(run["excluded"], 4)  # j04 and j06 fall under two terms each, counted once
        self.assertEqual(run["matched"], len(run["results"]) + run["excluded"])
        # Widening the search must not bring excluded jobs back.
        run = agent.run("zzz, no sales")
        self.assertTrue(run["widened"])
        self.assertNotIn("j10", {r["job"]["id"] for r in run["results"]})

    def test_excluded_work_is_judged_on_what_the_job_mainly_is(self):
        gone = lambda goal: {x["job"]["id"] for x in agent.run(goal)["removed"]}
        self.assertEqual(gone("AI roles. Exclude pure software engineering, deep ML research and sales-only roles."),
                         {"j04", "j10", "j11"})
        for goal, ids in (("no sales", {"j10"}), ("exclude outbound sales", {"j10"}), ("avoid AI/ML research", {"j11"}),
                          ("no hands-on coding", {"j04"}), ("exclude deep ML", {"j04", "j11"}),
                          ("exclude ML engineering", {"j04"}), ("exclude sales operations", set())):
            with self.subTest(goal=goal):
                self.assertEqual(gone(goal), ids)  # j12 mentions sales and ML engineering and always stays
        job = {**agent.job("j04"), "title": "Research Engineer Programme Manager", "category": "Program management",
               "responsibilities": ["Plan the roadmap", "Work with ML engineers to deploy models", "Report risks"]}
        self.assertEqual(agent.exclusion_reason(job, "software engineering"), "")
        bare = {**agent.job("j04"), "responsibilities": []}
        self.assertIn('title "Machine Learning Engineer"', agent.exclusion_reason(bare, "software engineering"))

    def test_every_removed_job_states_its_reason(self):
        run = agent.run("AI roles. Exclude sales-only roles, Riyadh and contract")
        self.assertTrue(run["removed"])
        self.assertTrue(all(r["phrase"] and r["reason"] for x in run["removed"] for r in x["reasons"]))
        sdr = next(x for x in run["removed"] if x["job"]["id"] == "j10")
        self.assertEqual(sdr["reasons"][0]["phrase"], "sales-only roles")
        self.assertIn("cold calls", sdr["reasons"][0]["reason"])

    def test_hyphens_phrases_lists_and_headings_are_kept_whole(self):
        goal = ("AI strategy roles\r\nExclude:\r\n- Pure software engineering\r\n2. Deep ML research\r\n"
                "- Sales-only roles\r\n\r\nPreferred locations: Dubai, Abu Dhabi\r\nEmployment type: Full-time")
        parsed = agent.parse_goal(goal)
        self.assertEqual(list(parsed["phrases"].values()),
                         ["Pure software engineering", "Deep ML research", "Sales-only roles"])
        self.assertEqual((parsed["locations"], parsed["employment_types"]), (["Abu Dhabi", "Dubai"], ["Full-time"]))
        parsed = agent.parse_goal("AI roles. Exclude sales-focused roles, customer-focused support and contract")
        self.assertEqual(parsed["exclusions"], ["sales focused", "customer focused support", "contract"])

    def test_a_goal_past_the_old_limit_is_not_cut_and_a_cut_never_splits_a_word(self):
        goal = "AI strategy. " + "Governance matters. " * 49 + "Exclude contract, sales-only roles"
        self.assertGreater(len(goal), 1000)  # the old limit ended this goal inside "sales-only"
        self.assertEqual(agent.parse_goal(agent.clip_goal(goal))["phrases"]["sales"], "sales-only roles")
        run = agent.run("word " * 799 + "ab sales-only")
        self.assertTrue(run["shortened"])
        self.assertTrue(run["goal"].endswith(" ab"))

    def test_goal_priorities_break_ties_only(self):
        top = [r["job"]["id"] for r in agent.run("ventures", q="")["results"]]
        self.assertEqual(top, ["j05"])
        order = [(r["score"], len(r["priorities_met"])) for r in agent.run("AI product roles, remote")["results"]]
        self.assertEqual(order, sorted(order, reverse=True))

    def test_complete_goal_is_kept(self):
        goal = "AI strategy " + "and governance " * 60 + "but no sales"
        self.assertGreater(len(goal), 800)
        run = agent.run(goal)
        self.assertEqual(run["goal"], goal)
        self.assertEqual(run["parsed"]["exclusions"], ["sales"])
        run = agent.run("\U0001f600" * 2000)
        self.assertIn("shortened", run["log"][0][3])

    def test_search_filters(self):
        self.assertEqual([j["id"] for j in agent.search(q="governance")], ["j03"])
        self.assertEqual({j["company"] for j in agent.search(q="synthetic pay")}, {"Synthetic Pay"})
        self.assertTrue(all(j["employment_type"] == "Contract" for j in agent.search(employment_type="Contract")))
        self.assertTrue(all(j["location"] == "Remote" for j in agent.search(location="Remote")))

    def test_score_follows_the_documented_formula(self):
        ev = agent.evaluate(agent.job("j01"))  # all required, 2/2 nice, years ok, Dubai full-time
        self.assertEqual((ev["score"], ev["band"], ev["missing"]), (100, "Strong match", []))
        ev = agent.evaluate(agent.job("j03"))  # 2/4 required, 1/1 nice, 1 year short, Abu Dhabi full-time
        expected = round(100 * (0.55 * 0.5 + 0.15 * 1 + 0.15 * 0.5 + 0.15 * 1))
        self.assertEqual(ev["score"], expected)
        self.assertEqual(ev["missing"], ["Model risk management", "Regulatory reporting"])
        self.assertEqual(ev["band"], "Potential match")

    def test_every_recommendation_has_a_reason_gaps_and_a_next_action(self):
        for j in agent.JOBS:
            ev = agent.evaluate(j)
            self.assertIn(ev["band"], ("Strong match", "Potential match", "Weak match"))
            self.assertTrue(ev["reason"] and ev["next_action"])
            for skill in ev["missing"]:
                self.assertIn(skill, ev["reason"])
                self.assertIn(skill, agent.explain(ev))
        self.assertEqual(agent.evaluate(agent.job("j10"))["band"], "Weak match")

    def test_weak_matches_cannot_be_approved_and_nothing_is_persisted(self):
        d = agent.Decisions()
        self.assertIsNone(d.record_decision("j10", "approved"))
        self.assertIsNone(d.record_decision("nope", "approved"))
        self.assertIsNone(d.record_decision("j01", "submit"))
        entry = d.record_decision("j01", "approved")
        self.assertTrue(entry["result"].startswith("Simulated"))
        self.assertIn("Nothing was sent", entry["result"])


class AgentServerTests(Phase3Server):
    def fingerprint(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.root.rglob("*")) if p.is_file()}

    def test_dashboard_needs_the_session(self):
        self.assertEqual(self.status(self.get("/agent")), 403)
        self.assertEqual(self.status(self.get("/agent/job/j01")), 403)
        self.assertEqual(self.status(self.post("/agent/decide", {"job": "j01", "decision": "approved"})), 403)

    def test_end_to_end_goal_evaluation_and_approval(self):
        cookie = self.session()
        before = self.fingerprint()
        real_connect = socket.socket.connect
        outbound = []

        def loopback_only(sock, address):
            if not (isinstance(address, tuple) and address[0] == "127.0.0.1"):
                outbound.append(address)
                raise AssertionError("outbound connection")
            return real_connect(sock, address)

        with mock.patch.object(socket.socket, "connect", loopback_only):
            # 1. Dashboard loads.
            home = self.body(self.get("/agent", cookie=cookie))
            self.assertIn("Job search agent", home)
            self.assertIn("synthetic demo data", home)
            self.assertNotIn("<script", home)
            # 2. Goal plus a search filter runs the agent.
            goal = urlencode({"goal": "AI strategy roles in Dubai", "location": "Dubai",
                              "type": "Full-time"})
            page = self.body(self.get(f"/agent?{goal}", cookie=cookie))
            for step in ("Understand goal", "Retrieve jobs", "Evaluate", "Rank and propose", "Human approval"):
                self.assertIn(step, page)
            self.assertIn("AI Transformation Manager", page)
            self.assertNotIn("Senior Product Manager", page)  # Remote, filtered out
            self.assertIn("Awaiting your approval", page)
            # 3. Selecting a job shows the evaluation and the missing skills.
            detail = self.body(self.get(f"/agent/job/j09?{goal}", cookie=cookie))
            for text in ("Missing requirements", "Executive leadership", "P&amp;L ownership",
                         "Score breakdown", "Deterministic template · no LLM"):
                self.assertIn(text, detail)
            # 4. Approval needs the CSRF token and our Origin.
            fields = {"job": "j01", "decision": "approved", "goal": "AI strategy roles in Dubai"}
            self.assertEqual(self.status(self.post("/agent/decide", fields, cookie=cookie)), 403)
            csrf = self.csrf(cookie, f"/agent?{goal}")
            self.assertEqual(self.status(self.post("/agent/decide", {**fields, "csrf": csrf}, cookie=cookie,
                                                   origin="http://evil.example")), 403)
            page = self.body(self.get(f"/agent?{goal}", cookie=cookie))
            self.assertNotIn("Simulated: an application draft", page)  # nothing recorded yet
            resp = self.post("/agent/decide", {**fields, "csrf": csrf}, cookie=cookie)
            self.assertEqual(self.status(resp), 303)
            self.assertRegex(resp.decode(), r"Location: /agent\?goal=AI\+strategy")
            page = self.body(self.get(f"/agent?{goal}", cookie=cookie))
            self.assertIn("Simulated: an application draft", page)
            self.assertIn("Approved (simulated)", page)
            # 5. A weak match has no proposed action and cannot be approved.
            weak = self.post("/agent/decide", {"job": "j10", "decision": "approved", "csrf": csrf}, cookie=cookie)
            self.assertEqual(self.status(weak), 409)
        self.assertEqual(outbound, [])
        self.assertEqual(before, self.fingerprint())  # no file written anywhere

    def test_any_location_survives_the_form_the_links_and_the_approval(self):
        cookie = self.session()
        goal = "AI roles in Abu Dhabi. " + "Governance matters. " * 30 + "Exclude sales and night shifts."
        form = {"goal": goal, "q": "", "location": "", "type": ""}  # exactly what the browser submits
        page = self.body(self.get("/agent?" + urlencode(form), cookie=cookie))
        self.assertIn("Filters applied: location=Any location; type=Any employment type; title/company=any.", page)
        self.assertNotRegex(page, r"<option[^>]* selected")
        self.assertIn("AI Transformation Manager", page)  # Dubai
        self.assertIn("sales (1 removed)", page)
        self.assertIn("Exclusions NOT enforced: night shifts.", page)
        shown, removed = page.split("<h2>Excluded jobs</h2>")
        self.assertNotIn("Sales Development Representative", shown)
        self.assertIn('You excluded "sales": mainly sales', removed)
        self.assertIn(f'value="{goal}"', page)
        self.assertIn("synthetic demo data", page)
        resp = self.post("/agent/decide", {"job": "j01", "decision": "approved", "goal": goal,
                                           "csrf": self.csrf(cookie, "/agent?" + urlencode(form))}, cookie=cookie)
        self.assertEqual(self.status(resp), 303)
        self.assertIn("Location: /agent?" + urlencode({"goal": goal}) + "#summary", resp.decode())
        # Choosing a location, then Any again with no goal, searches everything.
        page = self.body(self.get("/agent?" + urlencode({**form, "location": "Riyadh"}), cookie=cookie))
        self.assertIn('<option value="Riyadh" selected>', page)
        self.assertIn("location=Riyadh;", page)
        page = self.body(self.get("/agent?goal=&q=&location=&type=", cookie=cookie))
        self.assertIn("12 matched the search, 0 removed by exclusions, 12 kept.", page)

    def test_longest_goal_still_fits_the_decision_form(self):
        cookie = self.session()
        goal = agent.clip_goal("\u0645" * 1000)
        csrf = self.csrf(cookie, "/agent?goal=AI")
        resp = self.post("/agent/decide", {"job": "j01", "decision": "declined", "goal": goal, "csrf": csrf},
                         cookie=cookie)
        self.assertEqual(self.status(resp), 303)

    def test_hostile_input_is_escaped(self):
        cookie = self.session()
        page = self.body(self.get("/agent?" + urlencode({"goal": "<script>alert(1)</script>", "q": '"><b>x'}),
                                  cookie=cookie))
        self.assertNotIn("<script>alert", page)
        self.assertNotRegex(page, r'"><b>x')


if __name__ == "__main__":
    unittest.main()
