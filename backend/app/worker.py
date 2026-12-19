"""Background worker: claims jobs from PostgreSQL and runs their handlers.

    python3 -m backend.app.worker --once               # process one job, then exit
    python3 -m backend.app.worker --loop --idle 5      # keep processing

Evaluations need a model provider. None is configured by default, so evaluation jobs
fail with "no AI provider configured" and nothing is called or billed. A live provider
is opt-in (--provider groq-free, or the billed --provider anthropic) and every call goes through the AI core's budget plus
the organization's monthly budget. Tests pass a RecordedProvider or a fake client.

Handlers re-load everything from the database inside the job's tenant transaction;
they trust nothing in the payload except ids, which row-level security confines to the
job's organization.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import time
import uuid
from dataclasses import dataclass, field

from backend.ai_core.provider import (Budget, BudgetExceeded, GroqFreeProvider, ProviderError, RecordedProvider,
                                      possible_models)
from backend.ai_core.tasks import evaluate_fit

from . import audit, jobs, repositories as repo, services, usage
from .db import TenantRequired, WorkerGrant
from .environment import backend_environment
from .jobs import JobError


@dataclass
class Worker:
    db: object
    provider: object | None = None  # a ModelProvider; None: evaluations are refused
    name: str = field(default_factory=lambda: f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}")
    lease_seconds: int = 900

    # --- loop ----------------------------------------------------------------------

    def run_once(self) -> dict | None:
        """Claim and process one job. Returns a summary, or None if nothing was due."""
        claimed = jobs.claim(self.db, worker=self.name, lease_seconds=self.lease_seconds)
        if claimed is None:
            return None
        org, job_id, kind = claimed["org_id"], claimed["job_id"], claimed["kind"]
        # Every tenant transaction asks PostgreSQL for a capability bound to that
        # transaction and to this worker's live lease; losing the lease fails closed.
        grant = WorkerGrant(job_id=job_id, worker=self.name)
        lease_lost = {"job_id": job_id, "kind": kind, "status": "lease_lost"}
        handler = getattr(self, f"handle_{kind}", None)
        try:
            if handler is None:
                raise JobError(f"no handler for job kind {kind!r}", retryable=False)
            result = handler(org, job_id, grant)
        except TenantRequired:
            # Leave the lease to expire so a correctly configured worker can retry.
            return lease_lost
        except JobError as exc:
            return self._failed_or_lost(org, claimed, grant, str(exc), exc.retryable, exc.details, lease_lost)
        except Exception as exc:  # an unexpected fault: retry if attempts remain
            return self._failed_or_lost(org, claimed, grant, f"{type(exc).__name__}: internal error", True,
                                        {"error_type": type(exc).__name__}, lease_lost)
        try:
            with self.db.tenant(org, grant) as cur:
                jobs.succeed(cur, job_id, worker=self.name, result=result)
                audit.append(cur, org, "job.succeeded", actor_kind="worker", target_type="background_job",
                             target_id=job_id, details={"kind": kind, "attempt": claimed["attempt"]})
        except TenantRequired:
            return lease_lost
        return {"job_id": job_id, "kind": kind, "status": "succeeded", "result": result}

    def _failed_or_lost(self, org, claimed, grant, message, retryable, details, lease_lost) -> dict:
        try:
            return self._failed(org, claimed, grant, message, retryable, details)
        except TenantRequired:
            return lease_lost

    def _failed(self, org, claimed, grant, message: str, retryable: bool, details: dict) -> dict:
        error = {"message": message[:500], "retryable": retryable, **{k: v for k, v in details.items()
                                                                       if k != "message"}}
        with self.db.tenant(org, grant) as cur:
            status = jobs.fail(cur, claimed["job_id"], worker=self.name, attempt=claimed["attempt"],
                               max_attempts=claimed["max_attempts"], error=error, retryable=retryable)
            audit.append(cur, org, f"job.{'retry_scheduled' if status == 'queued' else status or 'lease_lost'}",
                         actor_kind="worker", target_type="background_job", target_id=claimed["job_id"],
                         details={"kind": claimed["kind"], "attempt": claimed["attempt"],
                                  "retryable": retryable, "error_kind": details.get("kind")})
        return {"job_id": claimed["job_id"], "kind": claimed["kind"], "status": status, "error": error}

    def run_until_idle(self, limit: int = 1000) -> list[dict]:
        done = []
        for _ in range(limit):
            summary = self.run_once()
            if summary is None:
                break
            done.append(summary)
        return done

    # --- handlers --------------------------------------------------------------------

    def _job(self, cur, job_id) -> dict:
        job = jobs.get_job(cur, job_id)
        if job is None:
            raise JobError("job not found in its organization", retryable=False)
        return job

    def handle_evaluate_fit(self, org, job_id, grant) -> dict:
        # Failures are written first and raised after the transaction commits: raising
        # inside db.tenant() would roll the failure record back.
        failure = None
        # 1. Load and reserve, in one short transaction.
        with self.db.tenant(org, grant) as cur:
            job = self._job(cur, job_id)
            evaluation = repo.get_evaluation(cur, job["payload"].get("evaluation_id"))
            if evaluation is None or evaluation["status"] != "pending":
                failure = JobError("evaluation missing or no longer pending", retryable=False,
                                   details={"kind": "not_pending"})
            else:
                failure, prepared = self._prepare_evaluation(cur, org, job, evaluation)
        if failure is not None:
            raise failure
        profile, posting, budget, usage_row, live = prepared

        # 2. Call the AI core outside any transaction (it can take minutes).
        outcome, result, error = None, None, None
        try:
            outcome, result = evaluate_fit.run(self.provider, profile["data"], posting["cleaned_text"],
                                               budget=budget, allow_flagged=evaluation["allow_flagged"],
                                               **self._settings())
        except (ProviderError, evaluate_fit.TaskError) as exc:  # PostingNeedsReview is a TaskError
            error = exc

        # 3. Record the outcome.
        with self.db.tenant(org, grant) as cur:
            if usage_row is not None:
                usage.finish_call(cur, usage_row["id"], budget, result=result,
                                  error=error if isinstance(error, ProviderError) else None)
            if isinstance(error, evaluate_fit.PostingNeedsReview):
                self._finish(cur, org, evaluation, "held", {"kind": "posting_needs_review",
                                                            "verdict": error.verdict})
                failure = JobError("posting held for review", retryable=False, details={"kind": "held"})
            elif error is not None:
                diag = getattr(error, "diagnostics", None) or {}
                info = {"kind": "budget" if isinstance(error, BudgetExceeded)
                        else diag.get("kind") or type(error).__name__,
                        "message": str(error)[:300], "billed": getattr(error, "billed", None)}
                self._finish(cur, org, evaluation, "failed", info)
                failure = JobError(f"evaluation failed: {info['kind']}", retryable=False, details=info)
            else:
                repo.complete_evaluation(cur, evaluation["id"], evaluation=outcome.to_dict(), model_result=result)
                audit.append(cur, org, "evaluation.completed", actor_kind="worker", target_type="job_evaluation",
                             target_id=evaluation["id"],
                             details={"overall": outcome.overall, "band": outcome.band, "scored": outcome.scored,
                                      "served_by": result.served_by, "recorded": result.recorded,
                                      "cost_usd": result.cost_usd, "prompt_version": outcome.prompt_version})
        if failure is not None:
            raise failure
        return {"evaluation_id": str(evaluation["id"]), "overall": outcome.overall, "band": outcome.band,
                "recorded": result.recorded}

    def _settings(self) -> dict:
        """The model and effort of a provider that serves only its own; otherwise the task's defaults."""
        return {"model": self.provider.model, "effort": self.provider.effort} \
            if isinstance(self.provider, GroqFreeProvider) else {}

    def _prepare_evaluation(self, cur, org, job, evaluation):
        """Inside the first transaction: load inputs, check budgets, reserve the worst
        case. Returns (failure, prepared); on failure the evaluation is already marked."""
        profile = repo.get_profile(cur, evaluation["profile_id"])
        posting = repo.get_posting(cur, evaluation["posting_id"], with_text=True)
        if profile is None or posting is None:
            self._finish(cur, org, evaluation, "failed", {"kind": "missing_input"})
            return JobError("profile or posting no longer exists", retryable=False,
                            details={"kind": "missing_input"}), None
        if posting["guard_needs_review"] and not evaluation["allow_flagged"]:
            # Held before any budget is reserved. evaluate_fit.run enforces the same
            # hold again; this only avoids reserving money for a call that cannot happen.
            self._finish(cur, org, evaluation, "held", {"kind": "posting_needs_review",
                                                        "verdict": posting["guard_verdict"]})
            return JobError("posting held for review", retryable=False, details={"kind": "held"}), None
        if self.provider is None:
            self._finish(cur, org, evaluation, "failed", {"kind": "no_provider"})
            return JobError("no AI provider configured", retryable=False, details={"kind": "no_provider"}), None
        request = evaluate_fit.build_request(profile["data"], posting["cleaned_text"], **self._settings())
        models = possible_models(self.provider, request)
        worst = Budget.worst_case(request, models)
        live = not isinstance(self.provider, RecordedProvider)
        if not live:  # a replay calls nothing and costs nothing
            return None, (profile, posting, Budget(max(worst or 1.0, 1.0)), None, False)
        # One budget decision per organization at a time, so two workers cannot both
        # spend the last of the month.
        # app_tenant_lock (0008) locks only keys of this transaction's own tenant.
        cur.execute("SELECT app_tenant_lock('budget')")
        remaining = usage.remaining_this_month(cur)
        per_call = float(job["payload"].get("budget_usd") or 1.0)
        if worst is None or worst > min(per_call, remaining):
            info = {"kind": "budget", "worst_case_usd": worst, "per_call_limit_usd": per_call,
                    "month_remaining_usd": remaining}
            self._finish(cur, org, evaluation, "failed", info)
            return JobError("budget would be exceeded", retryable=False, details=info), None
        usage_row = usage.begin_call(cur, worst_case_usd=worst, evaluation_id=evaluation["id"],
                                     job_id=job["id"], model=request.model)
        # The in-process Budget allows exactly this one call at its worst case.
        # A free model's is zero, which Budget does not accept as a limit.
        return None, (profile, posting, Budget(worst or 0.000001), usage_row, True)

    def _finish(self, cur, org, evaluation, status: str, error: dict) -> None:
        repo.finish_evaluation(cur, evaluation["id"], status=status, error=error)
        audit.append(cur, org, f"evaluation.{status}", actor_kind="worker", target_type="job_evaluation",
                     target_id=evaluation["id"], details={"kind": error.get("kind")})

    def handle_ingest_posting(self, org, job_id, grant) -> dict:
        """Store a posting whose text was submitted for background ingestion. No fetching:
        retrieving pages from job portals is not part of this phase."""
        with self.db.tenant(org, grant) as cur:
            job = self._job(cur, job_id)
            p = job["payload"]
            try:
                posting, created = services.ingest_posting(
                    cur, org, raw_text=p.get("raw_text") or "", title=p.get("title") or "",
                    company=p.get("company") or "", location=p.get("location"), url=p.get("url"),
                    source_id=p.get("source_id"), actor_kind="worker")
            except services.ServiceError as exc:
                raise JobError(str(exc), retryable=False, details={"kind": exc.code}) from None
            # The submitted text has served its purpose: keep the job record, drop the text.
            cur.execute("""UPDATE background_jobs SET payload = payload - 'raw_text'
                           WHERE org_id = app_current_org() AND id = %s""", (job_id,))
        return {"posting_id": str(posting["id"]), "created": created,
                "guard_needs_review": posting["guard_needs_review"]}

    def handle_update_application_status(self, org, job_id, grant) -> dict:
        """Record a status change (for example from a synced email). Records only; it
        never submits, sends or contacts anyone."""
        with self.db.tenant(org, grant) as cur:
            job = self._job(cur, job_id)
            p = job["payload"]
            if p.get("to_status") not in repo.APPLICATION_STATUSES:
                raise JobError("invalid status", retryable=False, details={"kind": "validation"})
            app = repo.change_application_status(cur, p.get("application_id"), to_status=p["to_status"],
                                                 note=p.get("note"), actor_user_id=None)
            if app is None:
                raise JobError("application not found", retryable=False, details={"kind": "not_found"})
            audit.append(cur, org, "application.status_changed", actor_kind="worker",
                         target_type="application", target_id=app["id"], details={"to_status": app["status"]})
        return {"application_id": str(app["id"]), "status": app["status"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    ap.add_argument("--idle", type=float, default=5.0, help="seconds to wait when the queue is empty")
    ap.add_argument("--provider", choices=["none", "groq-free", "anthropic"], default="none",
                    help="groq-free makes live calls on Groq's Free plan; anthropic makes live, billed calls; none refuses evaluation jobs")
    args = ap.parse_args(argv)
    environment = backend_environment()
    url = os.environ.get("APP_DATABASE_URL")
    if not url and environment != "production":
        url = os.environ.get("DATABASE_URL")
    if not url:
        print("APP_DATABASE_URL is not set", file=sys.stderr)
        return 2
    # The worker never holds the trusted authentication login: it has its own
    # jobsearch_worker_login, which can only claim jobs and enter a leased job's tenant.
    worker_url = os.environ.get("WORKER_DATABASE_URL")
    if not worker_url:
        print("WORKER_DATABASE_URL is not set", file=sys.stderr)
        return 2
    from .db import Database  # noqa: PLC0415
    provider = None
    if args.provider == "anthropic":
        from backend.ai_core.provider import AnthropicProvider  # noqa: PLC0415
        provider = AnthropicProvider()
    elif args.provider == "groq-free":
        try:
            provider = GroqFreeProvider()
        except ProviderError as exc:
            print(exc, file=sys.stderr)
            return 2
    worker = Worker(Database(url, worker_dsn=worker_url, verify_logins=True), provider=provider)
    if args.once:
        print(worker.run_once() or "no job due")
        return 0
    while True:
        if worker.run_once() is None:
            time.sleep(args.idle)


if __name__ == "__main__":
    sys.exit(main())
