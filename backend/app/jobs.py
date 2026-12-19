"""Background jobs on PostgreSQL: no extra infrastructure.

Lifecycle: queued -> running (a worker holds a lease) -> succeeded | failed | dead,
or back to queued with a delay when a retryable failure has attempts left. A running
job whose lease expires (the worker died) is claimed again; on its last attempt it
goes to dead instead (see worker_claim_job in migration 0007).

Idempotency: (org_id, kind, idempotency_key) is unique. Enqueueing the same key again
returns the existing job instead of creating a second one.

Retry policy: an AI evaluation gets one attempt. A retried model call is billed again,
and Phase 2.2 made one budgeted call exactly one request; re-running an evaluation is
a new request by a person. Other kinds retry up to three times with exponential
backoff. Payloads carry ids and settings, never personal data or document text.
"""

from __future__ import annotations

import json

KINDS = ("evaluate_fit", "ingest_posting", "process_resume", "update_application_status")
MAX_ATTEMPTS = {"evaluate_fit": 1, "ingest_posting": 3, "process_resume": 3, "update_application_status": 3}
BACKOFF_BASE_SECONDS = 30
BACKOFF_CAP_SECONDS = 900
JOB_COLS = ("id, kind, status, payload, idempotency_key, attempts, max_attempts, run_after, locked_until, "
            "locked_by, last_error, result, created_at, updated_at, finished_at")


class JobError(Exception):
    """A handler failure. retryable=False means retrying cannot help (bad input,
    a refused request, a held posting); True means it might (a transient fault)."""

    def __init__(self, message: str, *, retryable: bool, details: dict | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.details = details or {}


def backoff_seconds(attempt: int) -> int:
    return min(BACKOFF_BASE_SECONDS * 2 ** max(attempt - 1, 0), BACKOFF_CAP_SECONDS)


def enqueue(cur, kind: str, *, payload: dict, idempotency_key: str, created_by=None) -> tuple[dict, bool]:
    """Returns (job, created). An existing job with the same key is returned unchanged."""
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    cur.execute(f"""INSERT INTO background_jobs (org_id, kind, payload, idempotency_key, max_attempts, created_by)
                    VALUES (app_current_org(), %s, %s::jsonb, %s, %s, %s)
                    ON CONFLICT (org_id, kind, idempotency_key) DO NOTHING
                    RETURNING {JOB_COLS}""",
                (kind, json.dumps(payload), idempotency_key, MAX_ATTEMPTS[kind], created_by))
    row = cur.fetchone()
    if row is not None:
        return row, True
    cur.execute(f"""SELECT {JOB_COLS} FROM background_jobs
                    WHERE org_id = app_current_org() AND kind = %s AND idempotency_key = %s""",
                (kind, idempotency_key))
    return cur.fetchone(), False


def get_job(cur, job_id, *, owner=None) -> dict | None:
    """With an owner, only a job that user started: a job's result can carry their evaluation's score."""
    cur.execute(f"""SELECT {JOB_COLS} FROM background_jobs WHERE org_id = app_current_org() AND id = %s
                    AND (%s::uuid IS NULL OR created_by = %s::uuid)""",
                (job_id, *((str(owner),) * 2 if owner is not None else (None, None))))
    return cur.fetchone()


def claim(db, *, worker: str, lease_seconds: int = 300, kinds=KINDS) -> dict | None:
    """Claim the next runnable job of any organization on the worker's own control
    connection (jobsearch_worker_login). Returns its id, org, kind and attempt."""
    return db.claim_job(worker=worker, lease_seconds=lease_seconds, kinds=kinds)


def _owned(cur, job_id, worker: str) -> bool:
    cur.execute("""SELECT 1 FROM background_jobs WHERE org_id = app_current_org() AND id = %s
                   AND status = 'running' AND locked_by = %s FOR UPDATE""", (job_id, worker))
    return cur.fetchone() is not None


def succeed(cur, job_id, *, worker: str, result: dict) -> bool:
    """Mark done. False if this worker no longer holds the lease (another took over)."""
    if not _owned(cur, job_id, worker):
        return False
    cur.execute("""UPDATE background_jobs SET status = 'succeeded', result = %s::jsonb, locked_until = NULL,
                       locked_by = NULL, finished_at = now(), updated_at = now(), last_error = NULL
                   WHERE org_id = app_current_org() AND id = %s""", (json.dumps(result), job_id))
    return True


def fail(cur, job_id, *, worker: str, attempt: int, max_attempts: int, error: dict, retryable: bool) -> str | None:
    """Record a failure. Returns the new status: queued (retry later), failed (not
    retryable) or dead (attempts used up); None if the lease was lost."""
    if not _owned(cur, job_id, worker):
        return None
    if retryable and attempt < max_attempts:
        cur.execute("""UPDATE background_jobs SET status = 'queued', last_error = %s::jsonb, locked_until = NULL,
                           locked_by = NULL, run_after = now() + make_interval(secs => %s), updated_at = now()
                       WHERE org_id = app_current_org() AND id = %s""",
                    (json.dumps(error), backoff_seconds(attempt), job_id))
        return "queued"
    status = "dead" if retryable else "failed"
    cur.execute("""UPDATE background_jobs SET status = %s, last_error = %s::jsonb, locked_until = NULL,
                       locked_by = NULL, finished_at = now(), updated_at = now()
                   WHERE org_id = app_current_org() AND id = %s""", (status, json.dumps(error), job_id))
    return status


def public_view(job: dict) -> dict:
    """The job as the API shows it: no payload (internal ids and settings only, but
    there is no need to expose them)."""
    return {k: job[k] for k in ("id", "kind", "status", "attempts", "max_attempts", "run_after", "last_error",
                                "result", "created_at", "updated_at", "finished_at")}
