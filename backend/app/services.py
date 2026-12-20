"""Operations shared by the API and the workers. Each runs in the caller's tenant
transaction and writes its own audit event.

Postings go through tools/posting_guard.py (the same gate as the local workflow and
evaluate_fit); only the cleaned text is stored. Evaluations are never run inside a
request: they are queued, and a worker runs the existing evaluate_fit task.
"""

from __future__ import annotations

from backend.ai_core.tasks import evaluate_fit
from backend.ai_core.tasks.evaluate_fit import GUARD_FINDING_KEYS, posting_guard

from . import audit, jobs, repositories as repo


class ServiceError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}


def ingest_posting(cur, org_id, *, raw_text: str, title: str, company: str, location=None, url=None,
                   source_id=None, posted_at=None, retrieved_at=None, actor_user_id=None,
                   actor_kind: str = "user") -> tuple[dict, bool]:
    """Gate, de-duplicate and store a posting. Returns (posting, created)."""
    if source_id is not None and repo.get_source(cur, source_id) is None:
        raise ServiceError("not_found", "job source not found", status=404)
    cleaned, findings = posting_guard.guard(raw_text, "auto")
    verdict = findings["verdict"]
    if verdict == posting_guard.NO_TEXT_VERDICT or not cleaned.strip():
        raise ServiceError("posting_empty", verdict, status=422)
    existing = repo.find_posting_by_hash(cur, repo.content_hash(cleaned))
    if existing is not None:
        return existing, False
    needs_review = verdict.startswith("posting_guard: ⚠")
    guard_findings = {k: findings.get(k) for k in GUARD_FINDING_KEYS}
    posting = repo.create_posting(cur, title=title, company=company, location=location, url=url,
                                  source_id=source_id, cleaned_text=cleaned, guard_verdict=verdict,
                                  guard_needs_review=needs_review, guard_findings=guard_findings,
                                  created_by=actor_user_id, posted_at=posted_at)
    audit.append(cur, org_id, "posting.created", actor_kind=actor_kind, actor_user_id=actor_user_id,
                 target_type="job_posting", target_id=posting["id"],
                 details={"guard_needs_review": needs_review, "guard_verdict": verdict,
                          "content_sha256": posting["content_sha256"],
                          **({"retrieved_at": retrieved_at.isoformat()} if retrieved_at is not None else {})})
    return posting, True


def request_evaluation(cur, org_id, *, profile_id, posting_id, allow_flagged: bool, budget_usd: float,
                       idempotency_key: str, actor_user_id) -> tuple[dict, dict, bool]:
    """Create a pending evaluation and queue it. The same idempotency key returns the
    first request's evaluation and job. Returns (evaluation, job, created)."""
    # A key belongs to the person who sent it: a colleague reusing one must not get this evaluation back.
    idempotency_key = f"{actor_user_id}:{idempotency_key}"
    cur.execute("SELECT app_tenant_lock('evaluate', %s)", (idempotency_key,))
    cur.execute("""SELECT id FROM background_jobs WHERE org_id = app_current_org() AND kind = 'evaluate_fit'
                   AND idempotency_key = %s""", (idempotency_key,))
    found = cur.fetchone()
    if found is not None:
        job = jobs.get_job(cur, found["id"])
        evaluation = repo.get_evaluation(cur, job["payload"]["evaluation_id"])
        return evaluation, job, False
    profile = repo.get_profile(cur, profile_id, owner=actor_user_id)
    posting = repo.get_posting(cur, posting_id)
    if profile is None or posting is None:
        raise ServiceError("not_found", "candidate profile or job posting not found", status=404)
    if posting["guard_needs_review"] and not allow_flagged:
        # The AI core holds a flagged posting too; refusing here avoids queueing a job
        # that can only be held. allow_flagged is the person's explicit decision.
        raise ServiceError("posting_needs_review", posting["guard_verdict"], status=409,
                           details={"guard_findings": posting["guard_findings"]})
    evaluation = repo.create_evaluation(cur, profile_id=profile_id, posting_id=posting_id,
                                        allow_flagged=allow_flagged, created_by=actor_user_id)
    job, _ = jobs.enqueue(cur, "evaluate_fit", idempotency_key=idempotency_key, created_by=actor_user_id,
                          payload={"evaluation_id": str(evaluation["id"]), "budget_usd": budget_usd})
    repo.attach_evaluation_job(cur, evaluation["id"], job["id"])
    evaluation = repo.get_evaluation(cur, evaluation["id"])
    audit.append(cur, org_id, "evaluation.requested", actor_kind="user", actor_user_id=actor_user_id,
                 target_type="job_evaluation", target_id=evaluation["id"],
                 details={"job_id": job["id"], "posting_id": posting_id, "profile_id": profile_id,
                          "allow_flagged": allow_flagged, "budget_usd": budget_usd,
                          "prompt_version": evaluate_fit.PROMPT_VERSION})
    return evaluation, job, True
