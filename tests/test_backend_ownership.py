"""One candidate must never reach another's records, even inside the same organization."""

import json
import unittest
import uuid

from backend.ai_core.provider import GroqFreeProvider, ModelRefused, ModelTruncated, ProviderError, RecordedProvider, redact
from backend.ai_core.tasks import evaluate_fit
from tests import test_backend_ai_core as core
from tests import test_backend_platform as platform
from tests.test_backend_platform import CASE_DIR, DEPS, POSTING, PROFILE

if DEPS:
    from backend.app import provisioning
    from backend.app.worker import Worker


def setUpModule():
    platform.setUpModule()


def tearDownModule():
    platform.tearDownModule()


@unittest.skipUnless(DEPS, "needs psycopg2, starlette and PostgreSQL server binaries")
class OwnershipTests(platform.PlatformTest):
    """The owner of the records is a plain member; the others include the organization's owner."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with cls.db.owner() as cur:
            cls.alex, cls.sam, cls.admin = (
                provisioning.create_user(cur, email=f"{n}-{uuid.uuid4()}@example.test")["id"] for n in "abc")
            for user, role in ((cls.alex, "member"), (cls.sam, "member"), (cls.admin, "admin")):
                provisioning.add_member(cur, org_id=cls.org_a, user_id=user, role=role)

    def setUp(self):
        self.mine = self.h(self.alex)
        self.pid, self.post = self.profile(self.mine), self.posting()
        made = self.api.post("/api/v1/evaluations", headers={**self.mine, "idempotency-key": "k"},
                             json={"profile_id": self.pid, "posting_id": self.post}).json()
        self.eid, self.jid = made["evaluation"]["id"], made["job"]["id"]
        Worker(self.db, provider=RecordedProvider(CASE_DIR / "recording.json")).run_until_idle()
        self.aid = self.api.post("/api/v1/applications", headers=self.mine,
                                 json={"profile_id": self.pid, "posting_id": self.post, "status": "applied"}).json()["id"]
        self.others = {"colleague": self.h(self.sam), "admin": self.h(self.admin), "owner": self.h(),
                       "viewer": self.h(self.viewer_a)}

    def test_every_route_by_id_is_refused_and_changes_nothing(self):
        v1, resume = "/api/v1", {"filename": "cv.pdf", "media_type": "application/pdf", "byte_size": 10, "sha256": "a" * 64}
        reads = [f"/candidate-profiles/{self.pid}", f"/candidate-profiles/{self.pid}/resumes", f"/evaluations/{self.eid}",
                 f"/applications/{self.aid}", f"/applications/{self.aid}/events", f"/jobs/{self.jid}"]
        writes = [("PATCH", f"/candidate-profiles/{self.pid}", {"display_name": "taken"}),
                  ("PATCH", f"/candidate-profiles/{self.pid}", {"data": {"skills": ["taken"]}}),
                  ("DELETE", f"/candidate-profiles/{self.pid}", None),
                  ("POST", f"/candidate-profiles/{self.pid}/resumes", resume),
                  ("POST", "/evaluations", {"profile_id": self.pid, "posting_id": self.post}),
                  ("POST", "/applications", {"profile_id": self.pid, "posting_id": self.post}),
                  ("POST", f"/applications/{self.aid}/events", {"event_type": "status_change", "to_status": "rejected"}),
                  ("POST", f"/applications/{self.aid}/events", {"event_type": "note", "note": "x"})]
        for path in reads:
            self.assertEqual(self.api.get(v1 + path, headers=self.mine).status_code, 200, path)
        before = [self.api.get(v1 + path, headers=self.mine).json() for path in reads]
        for who, headers in self.others.items():
            for path in reads:
                with self.subTest(who=who, read=path):
                    self.assert_error(self.api.get(v1 + path, headers=headers), 404, "not_found")
            for method, path, payload in writes:
                with self.subTest(who=who, method=method, path=path):
                    status = self.api.request(method, v1 + path, headers=headers, json=payload).status_code
                    self.assertEqual(status, 403 if who == "viewer" else 404)
        self.assertEqual([self.api.get(v1 + path, headers=self.mine).json() for path in reads], before)

    def test_lists_and_counts_hold_only_the_callers_records(self):
        for path, key in (("candidate-profiles", self.pid), ("evaluations", self.eid), ("applications", self.aid),
                          (f"evaluations?posting_id={self.post}", self.eid), ("applications?status=applied", self.aid)):
            self.assertIn(key, [x["id"] for x in self.api.get(f"/api/v1/{path}", headers=self.mine).json()["items"]])
            for who, headers in self.others.items():
                with self.subTest(who=who, path=path):
                    self.assertEqual(self.api.get(f"/api/v1/{path}", headers=headers).json()["items"], [])
        own = self.api.get("/api/v1/dashboard", headers=self.mine).json()
        self.assertGreaterEqual(own["ai_evaluations"], 1)
        for who, headers in self.others.items():
            seen = self.api.get("/api/v1/dashboard", headers=headers).json()
            self.assertEqual((seen["ai_evaluations"], seen["applications"], seen["follow_ups"]), (0, {}, []), who)

    def test_reusing_a_colleagues_idempotency_key_does_not_return_their_evaluation(self):
        theirs = self.profile(self.h(self.sam))
        r = self.api.post("/api/v1/evaluations", headers={**self.h(self.sam), "idempotency-key": "k"},
                          json={"profile_id": theirs, "posting_id": self.post})
        self.assertEqual((r.status_code, r.json()["created"]), (202, True), r.text)
        self.assertNotEqual(r.json()["evaluation"]["id"], self.eid)

    def test_the_audit_log_shows_an_admin_no_profile_content(self):
        log = self.api.get("/api/v1/audit-events?limit=500", headers=self.others["admin"])
        self.assertEqual(log.status_code, 200)
        self.assertIn(self.pid, log.text)
        self.assertNotIn("Alex Morgan", log.text)
        self.assertNotIn(PROFILE["skills"][0] if isinstance(PROFILE["skills"][0], str) else "\0", log.text)

    def test_a_free_call_is_labelled_and_recorded_at_no_cost(self):
        pid, post = self.profile(self.mine), self.posting()
        eid = self.api.post("/api/v1/evaluations", headers=self.mine,
                            json={"profile_id": pid, "posting_id": post}).json()["evaluation"]["id"]
        provider, sent = groq(answer(core.FIXTURE))
        Worker(self.db, provider=provider).run_until_idle()
        ev = self.api.get(f"/api/v1/evaluations/{eid}", headers=self.mine).json()
        self.assertEqual((ev["status"], ev["served_by"], ev["result"]["model"]["recorded"], len(sent)),
                         ("completed", "groq-free/openai/gpt-oss-120b", False, 1))
        [rec] = [x for x in self.api.get("/api/v1/usage", headers=self.h()).json()["records"] if x["evaluation_id"] == eid]
        self.assertEqual((rec["status"], rec["confirmed_usd"], rec["reserved_usd"]), ("confirmed", 0.0, 0.0))


# --- the Groq Free plan adapter, against fake responses ---------------------------------------

KEY = "gsk_" + "synthetic" * 4


class Reply:
    def __init__(self, status=200, doc=None, headers=None):
        self.status_code, self._doc, self.headers = status, doc, headers or {}

    def json(self):
        if self._doc is None:
            raise ValueError("not JSON")
        return self._doc


def answer(data, stop="stop", **message):
    return Reply(doc={"id": "r1", "model": "openai/gpt-oss-120b", "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                      "choices": [{"finish_reason": stop, "message": {"content": json.dumps(data), **message}}]})


def groq(reply):
    sent = []

    def post(url, **kwargs):
        sent.append((url, kwargs))
        if isinstance(reply, Exception):
            raise reply
        return reply
    return GroqFreeProvider(environ={"GROQ_API_KEY": KEY, "GROQ_FREE_PLAN": "1"}, post=post), sent


class GroqFreeProviderTests(unittest.TestCase):
    def call(self, reply, posting=POSTING):
        provider, self.sent = groq(reply)
        return evaluate_fit.run(provider, PROFILE, posting, model=provider.model, effort=provider.effort)

    def test_needs_a_key_and_the_operators_free_plan_confirmation(self):
        for env in ({}, {"GROQ_API_KEY": KEY}, {"GROQ_FREE_PLAN": "1"}):
            with self.subTest(env=sorted(env)), self.assertRaises(ProviderError) as e:
                GroqFreeProvider(environ=env)
            self.assertNotIn(KEY, str(e.exception))

    def test_sends_one_strict_request_without_redirects(self):
        outcome, result = self.call(answer(core.FIXTURE))
        [(url, sent)] = self.sent
        self.assertEqual(url, "https://api.groq.com/openai/v1/chat/completions")
        self.assertFalse(sent["follow_redirects"])
        self.assertEqual(sent["json"]["model"], "openai/gpt-oss-120b")
        self.assertTrue(sent["json"]["response_format"]["json_schema"]["strict"])
        self.assertNotIn(KEY, json.dumps(sent["json"]))
        self.assertEqual((result.cost_usd, result.recorded, result.served_by),
                         (0.0, False, "groq-free/openai/gpt-oss-120b"))
        self.assertIsNotNone(outcome.overall)

    def test_a_failed_gate_gives_no_score_whatever_the_model_scored(self):
        data = json.loads(json.dumps(core.FIXTURE))
        data["location"]["verdict"] = "FAIL"
        data["scores"] = dict.fromkeys(data["scores"], 100)
        outcome, _ = self.call(answer(data))
        self.assertIsNone(outcome.overall)

    def test_failures_are_named_and_never_hold_the_key(self):
        bad = json.loads(json.dumps(core.FIXTURE))
        bad["scores"] = dict.fromkeys(bad["scores"], 900)
        for reply, kind, cls in ((Reply(429, headers={"retry-after": "7"}), "rate_limit", ProviderError),
                                 (Reply(401), "authentication", ProviderError), (Reply(302), "status", ProviderError),
                                 (Reply(404), "model_unavailable", ProviderError), (Reply(503), "status", ProviderError),
                                 (Reply(200), "bad_response", ProviderError),
                                 (RuntimeError(f"Bearer {KEY}"), "connection", ProviderError),
                                 (answer({}, stop="length"), "truncated", ModelTruncated),
                                 (answer({}, refusal="no"), "refusal", ModelRefused),
                                 (answer(bad), None, evaluate_fit.TaskError)):
            with self.subTest(kind=kind, cls=cls.__name__), self.assertRaises(cls) as e:
                self.call(reply)
            self.assertEqual(getattr(e.exception, "diagnostics", {}).get("kind"), kind)
            self.assertNotIn(KEY, str(e.exception))
            self.assertEqual(len(self.sent), 1)  # never retried

    def test_a_groq_key_is_redacted_from_any_text(self):
        self.assertEqual(redact(f"key {KEY} refused"), "key gsk_[REDACTED] refused")

    def test_a_posting_too_long_for_the_free_quota_is_refused_before_sending(self):
        with self.assertRaises(ProviderError) as e:
            self.call(answer(core.FIXTURE), posting=POSTING + "\n" + "Plan and deliver the work. " * 1500)
        self.assertEqual((e.exception.diagnostics["kind"], self.sent), ("too_long", []))


if __name__ == "__main__":
    unittest.main()
