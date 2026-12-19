"""Tenant-scoped data access.

Every function takes a cursor from Database.tenant(org_id). Row-level security already
limits each statement to that organization; the queries also filter on
app_current_org() explicitly, as a second line of defence. A row of another
organization is indistinguishable from a missing row: functions return None and the
API answers 404.

Inserts take org_id from app_current_org(), never from caller input.
"""

from __future__ import annotations

import hashlib
import json

ORG = "app_current_org()"

PROFILE_COLS = "id, display_name, data, is_synthetic, created_by, created_at, updated_at"
RESUME_COLS = "id, profile_id, filename, media_type, byte_size, sha256, storage_key, status, created_at"
SOURCE_COLS = "id, kind, name, base_url, enabled, created_at"
POSTING_COLS = ("id, source_id, title, company, location, url, posted_at, content_sha256, guard_verdict, "
                "guard_needs_review, guard_findings, status, created_at")
EVAL_COLS = ("id, profile_id, posting_id, job_id, status, prompt_version, requested_model, served_by, "
             "fallback_used, scored, overall, band, gates, scores, result, request_sha256, request_id, error, "
             "allow_flagged, created_at, completed_at")
APP_COLS = "id, profile_id, posting_id, status, created_at, updated_at"
EVENT_COLS = "id, application_id, event_type, from_status, to_status, note, actor_user_id, occurred_at"

APPLICATION_STATUSES = ("drafted", "applied", "interview", "offer", "hired", "rejected", "no_response",
                        "offer_declined", "withdrawn")


def _jsonb(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# --- candidate profiles -------------------------------------------------------------
#
# Row-level security confines every query to one organization. `owner` narrows it to one
# person: the user who created the profile, and the evaluations and applications made for
# it. Every API route passes it, for administrators too. Only the worker, which acts on a
# job already accepted from its owner, leaves it out.

_OWN_PROFILE = " AND (%s::uuid IS NULL OR created_by = %s::uuid)"
_OWN_RECORD = f""" AND (%s::uuid IS NULL OR profile_id IN
                     (SELECT id FROM candidate_profiles WHERE org_id = {ORG} AND created_by = %s::uuid))"""


def _own(owner) -> tuple:
    return (str(owner),) * 2 if owner is not None else (None, None)


def create_profile(cur, *, display_name: str, data: dict, is_synthetic: bool, created_by) -> dict:
    # `json` column: stored as given, key order included (see migration 0001).
    cur.execute(f"""INSERT INTO candidate_profiles (org_id, display_name, data, is_synthetic, created_by)
                    VALUES ({ORG}, %s, %s::json, %s, %s) RETURNING {PROFILE_COLS}""",
                (display_name, _jsonb(data), is_synthetic, created_by))
    return cur.fetchone()


def get_profile(cur, profile_id, *, owner=None) -> dict | None:
    cur.execute(f"SELECT {PROFILE_COLS} FROM candidate_profiles WHERE org_id = {ORG} AND id = %s{_OWN_PROFILE}",
                (profile_id, *_own(owner)))
    return cur.fetchone()


def list_profiles(cur, *, owner=None, limit: int = 50, offset: int = 0) -> list[dict]:
    cur.execute(f"""SELECT id, display_name, is_synthetic, created_by, created_at, updated_at FROM candidate_profiles
                    WHERE org_id = {ORG}{_OWN_PROFILE} ORDER BY created_at DESC, id LIMIT %s OFFSET %s""",
                (*_own(owner), limit, offset))
    return cur.fetchall()


def get_own_profile(cur, user_id) -> dict | None:
    """The profile this user created in the current organization (the newest, if several)."""
    cur.execute(f"""SELECT {PROFILE_COLS} FROM candidate_profiles WHERE org_id = {ORG} AND created_by = %s
                    ORDER BY created_at DESC, id LIMIT 1""", (str(user_id),))
    return cur.fetchone()


def update_profile(cur, profile_id, *, display_name: str | None = None, data: dict | None = None,
                   owner=None) -> dict | None:
    sets, params = [], []
    if display_name is not None:
        sets.append("display_name = %s")
        params.append(display_name)
    if data is not None:
        sets.append("data = %s::json")
        params.append(_jsonb(data))
    if not sets:
        return get_profile(cur, profile_id, owner=owner)
    cur.execute(f"""UPDATE candidate_profiles SET {', '.join(sets)}, updated_at = now()
                    WHERE org_id = {ORG} AND id = %s{_OWN_PROFILE} RETURNING {PROFILE_COLS}""",
                (*params, profile_id, *_own(owner)))
    return cur.fetchone()


def delete_profile(cur, profile_id, *, owner=None) -> bool:
    cur.execute(f"DELETE FROM candidate_profiles WHERE org_id = {ORG} AND id = %s{_OWN_PROFILE}",
                (profile_id, *_own(owner)))
    return cur.rowcount == 1


# --- resumes (metadata only) ----------------------------------------------------------

def create_resume(cur, profile_id, *, filename: str, media_type: str, byte_size: int, sha256: str) -> dict:
    # The storage key is generated here, never taken from the client: random, prefixed by tenant.
    cur.execute(f"""INSERT INTO resumes (org_id, profile_id, filename, media_type, byte_size, sha256, storage_key)
                    VALUES ({ORG}, %s, %s, %s, %s, %s,
                            'tenants/' || {ORG}::text || '/resumes/' || gen_random_uuid()::text)
                    RETURNING {RESUME_COLS}""", (profile_id, filename, media_type, byte_size, sha256))
    return cur.fetchone()


def list_resumes(cur, profile_id) -> list[dict]:
    cur.execute(f"SELECT {RESUME_COLS} FROM resumes WHERE org_id = {ORG} AND profile_id = %s "
                "ORDER BY created_at DESC", (profile_id,))
    return cur.fetchall()


def get_resume(cur, resume_id) -> dict | None:
    cur.execute(f"SELECT {RESUME_COLS} FROM resumes WHERE org_id = {ORG} AND id = %s", (resume_id,))
    return cur.fetchone()


def set_resume_status(cur, resume_id, status: str) -> None:
    cur.execute(f"UPDATE resumes SET status = %s, updated_at = now() WHERE org_id = {ORG} AND id = %s",
                (status, resume_id))


# --- job sources and postings ---------------------------------------------------------

def create_source(cur, *, kind: str, name: str, base_url: str | None) -> dict:
    cur.execute(f"""INSERT INTO job_sources (org_id, kind, name, base_url) VALUES ({ORG}, %s, %s, %s)
                    RETURNING {SOURCE_COLS}""", (kind, name, base_url))
    return cur.fetchone()


def list_sources(cur) -> list[dict]:
    cur.execute(f"SELECT {SOURCE_COLS} FROM job_sources WHERE org_id = {ORG} ORDER BY created_at")
    return cur.fetchall()


def get_source(cur, source_id) -> dict | None:
    cur.execute(f"SELECT {SOURCE_COLS} FROM job_sources WHERE org_id = {ORG} AND id = %s", (source_id,))
    return cur.fetchone()


def content_hash(cleaned_text: str) -> str:
    return hashlib.sha256(cleaned_text.encode("utf-8")).hexdigest()


def find_posting_by_hash(cur, sha: str) -> dict | None:
    cur.execute(f"SELECT {POSTING_COLS} FROM job_postings WHERE org_id = {ORG} AND content_sha256 = %s", (sha,))
    return cur.fetchone()


def create_posting(cur, *, title: str, company: str, location: str | None, url: str | None, source_id,
                   cleaned_text: str, guard_verdict: str, guard_needs_review: bool, guard_findings: dict,
                   created_by, posted_at=None) -> dict:
    cur.execute(f"""INSERT INTO job_postings (org_id, source_id, title, company, location, url, cleaned_text,
                        content_sha256, guard_verdict, guard_needs_review, guard_findings, created_by,
                        posted_at)
                    VALUES ({ORG}, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                    RETURNING {POSTING_COLS}""",
                (source_id, title, company, location, url, cleaned_text, content_hash(cleaned_text),
                 guard_verdict, guard_needs_review, _jsonb(guard_findings), created_by, posted_at))
    return cur.fetchone()


def get_posting(cur, posting_id, *, with_text: bool = False) -> dict | None:
    cols = POSTING_COLS + (", cleaned_text" if with_text else "")
    cur.execute(f"SELECT {cols} FROM job_postings WHERE org_id = {ORG} AND id = %s", (posting_id,))
    return cur.fetchone()


def find_posting_by_url(cur, url: str) -> dict | None:
    cur.execute(f"SELECT {POSTING_COLS} FROM job_postings WHERE org_id = {ORG} AND url = %s LIMIT 1", (url,))
    return cur.fetchone()


def list_open_postings_with_text(cur, limit: int = 200) -> list[dict]:
    cur.execute(f"""SELECT {POSTING_COLS}, cleaned_text FROM job_postings WHERE org_id = {ORG} AND status = 'open'
                    ORDER BY created_at DESC, id LIMIT %s""", (limit,))
    return cur.fetchall()


def list_postings(cur, *, limit: int = 50, offset: int = 0) -> list[dict]:
    cur.execute(f"""SELECT {POSTING_COLS} FROM job_postings WHERE org_id = {ORG}
                    ORDER BY created_at DESC, id LIMIT %s OFFSET %s""", (limit, offset))
    return cur.fetchall()


# --- evaluations ---------------------------------------------------------------------

def create_evaluation(cur, *, profile_id, posting_id, allow_flagged: bool, created_by) -> dict:
    cur.execute(f"""INSERT INTO job_evaluations (org_id, profile_id, posting_id, allow_flagged, created_by)
                    VALUES ({ORG}, %s, %s, %s, %s) RETURNING {EVAL_COLS}""",
                (profile_id, posting_id, allow_flagged, created_by))
    return cur.fetchone()


def attach_evaluation_job(cur, evaluation_id, job_id) -> None:
    cur.execute(f"UPDATE job_evaluations SET job_id = %s WHERE org_id = {ORG} AND id = %s", (job_id, evaluation_id))


def get_evaluation(cur, evaluation_id, *, owner=None) -> dict | None:
    cur.execute(f"SELECT {EVAL_COLS} FROM job_evaluations WHERE org_id = {ORG} AND id = %s{_OWN_RECORD}",
                (evaluation_id, *_own(owner)))
    return cur.fetchone()


def list_evaluations(cur, *, owner=None, posting_id=None, limit: int = 50) -> list[dict]:
    where, params = f"org_id = {ORG}{_OWN_RECORD}", [*_own(owner)]
    if posting_id is not None:
        where += " AND posting_id = %s"
        params.append(posting_id)
    cur.execute(f"""SELECT id, profile_id, posting_id, job_id, status, overall, band, scored, served_by,
                           created_at, completed_at
                    FROM job_evaluations WHERE {where} ORDER BY created_at DESC LIMIT %s""", (*params, limit))
    return cur.fetchall()


def complete_evaluation(cur, evaluation_id, *, evaluation: dict, model_result) -> None:
    cur.execute(f"""UPDATE job_evaluations SET status = 'completed', prompt_version = %s, requested_model = %s,
                        served_by = %s, fallback_used = %s, scored = %s, overall = %s, band = %s,
                        gates = %s::jsonb, scores = %s::jsonb, result = %s::jsonb, request_sha256 = %s,
                        request_id = %s, error = NULL, completed_at = now()
                    WHERE org_id = {ORG} AND id = %s""",
                (evaluation["prompt_version"], model_result.requested_model, model_result.served_by,
                 model_result.fallback_used, evaluation["scored"], evaluation["overall"], evaluation["band"],
                 _jsonb(evaluation["gates"]), _jsonb(evaluation["scores"]), _jsonb(evaluation),
                 model_result.request_sha256, model_result.request_id, evaluation_id))


def finish_evaluation(cur, evaluation_id, *, status: str, error: dict) -> None:
    cur.execute(f"""UPDATE job_evaluations SET status = %s, error = %s::jsonb, completed_at = now()
                    WHERE org_id = {ORG} AND id = %s""", (status, _jsonb(error), evaluation_id))


# --- applications --------------------------------------------------------------------

def create_application(cur, *, profile_id, posting_id, status: str, created_by) -> dict:
    cur.execute(f"""INSERT INTO applications (org_id, profile_id, posting_id, status, created_by)
                    VALUES ({ORG}, %s, %s, %s, %s) RETURNING {APP_COLS}""",
                (profile_id, posting_id, status, created_by))
    app = cur.fetchone()
    add_application_event(cur, app["id"], event_type="created", from_status=None, to_status=status,
                          note=None, actor_user_id=created_by)
    return app


def get_application(cur, application_id, *, owner=None, for_update: bool = False) -> dict | None:
    cur.execute(f"SELECT {APP_COLS} FROM applications WHERE org_id = {ORG} AND id = %s{_OWN_RECORD}"
                + (" FOR UPDATE" if for_update else ""), (application_id, *_own(owner)))
    return cur.fetchone()


def list_applications(cur, *, owner=None, status: str | None = None, limit: int = 50) -> list[dict]:
    where, params = f"org_id = {ORG}{_OWN_RECORD}", [*_own(owner)]
    if status:
        where += " AND status = %s"
        params.append(status)
    cur.execute(f"""SELECT {", ".join("a." + c for c in APP_COLS.split(", "))}, p.title, p.company, p.url
                      FROM (SELECT org_id, {APP_COLS} FROM applications WHERE {where} ORDER BY updated_at DESC LIMIT %s) a
                      JOIN job_postings p ON p.org_id = a.org_id AND p.id = a.posting_id
                     ORDER BY a.updated_at DESC""", (*params, limit))
    return cur.fetchall()


def change_application_status(cur, application_id, *, to_status: str, note: str | None, actor_user_id) -> dict | None:
    app = get_application(cur, application_id, for_update=True)
    if app is None:
        return None
    if app["status"] != to_status:
        cur.execute(f"""UPDATE applications SET status = %s, updated_at = now()
                        WHERE org_id = {ORG} AND id = %s""", (to_status, application_id))
        add_application_event(cur, application_id, event_type="status_change", from_status=app["status"],
                              to_status=to_status, note=note, actor_user_id=actor_user_id)
    return get_application(cur, application_id)


def add_application_event(cur, application_id, *, event_type: str, from_status, to_status, note,
                          actor_user_id) -> dict:
    cur.execute(f"""INSERT INTO application_events (org_id, application_id, event_type, from_status, to_status,
                                                    note, actor_user_id)
                    VALUES ({ORG}, %s, %s, %s, %s, %s, %s) RETURNING {EVENT_COLS}""",
                (application_id, event_type, from_status, to_status, note, actor_user_id))
    return cur.fetchone()


def list_application_events(cur, application_id) -> list[dict]:
    cur.execute(f"""SELECT {EVENT_COLS} FROM application_events WHERE org_id = {ORG} AND application_id = %s
                    ORDER BY occurred_at, created_at""", (application_id,))
    return cur.fetchall()


# --- audit (read) --------------------------------------------------------------------

def list_audit_events(cur, *, limit: int = 100, after_seq: int = 0) -> list[dict]:
    cur.execute(f"""SELECT id, seq, action, actor_kind, actor_user_id, target_type, target_id, details, hash,
                           created_at
                    FROM audit_events WHERE org_id = {ORG} AND seq > %s ORDER BY seq LIMIT %s""",
                (after_seq, limit))
    return cur.fetchall()


def ensure_feed_source(cur, name: str, base_url: str) -> dict:
    cur.execute(f"""INSERT INTO job_sources (org_id, kind, name, base_url) VALUES ({ORG}, 'feed', %s, %s)
                    ON CONFLICT (org_id, kind, name) DO UPDATE SET base_url = EXCLUDED.base_url
                    RETURNING {SOURCE_COLS}""", (name, base_url))
    return cur.fetchone()


def list_discovery_runs(cur, limit: int = 20) -> list[dict]:
    """Past discovery runs of the organization, newest first, read from the audit chain."""
    cur.execute("""SELECT seq AS audit_seq, created_at, details FROM audit_events
                    WHERE org_id = app_current_org() AND action = 'discovery.completed'
                    ORDER BY seq DESC LIMIT %s""", (limit,))
    return cur.fetchall()


def pipeline_summary(cur, owner) -> dict:
    """Counts for one person's dashboard, all from stored rows. Postings are shared by the organization."""
    cur.execute(f"""SELECT (SELECT count(*) FROM job_postings WHERE org_id = {ORG}) AS jobs_discovered,
                           (SELECT count(*) FROM job_evaluations WHERE org_id = {ORG} AND status = 'completed'
                                   {_OWN_RECORD}) AS ai_evaluations""", _own(owner))
    out = dict(cur.fetchone())
    cur.execute(f"SELECT status, count(*) AS n FROM applications WHERE org_id = {ORG}{_OWN_RECORD} GROUP BY status",
                _own(owner))
    out["applications"] = {r["status"]: r["n"] for r in cur.fetchall()}
    cur.execute(f"""SELECT a.id, p.title, p.company, a.updated_at FROM applications a
                      JOIN job_postings p ON p.org_id = a.org_id AND p.id = a.posting_id
                     WHERE a.org_id = {ORG} AND a.status = 'applied' AND a.updated_at < now() - interval '7 days'
                       {_OWN_RECORD}
                     ORDER BY a.updated_at LIMIT 20""", _own(owner))
    out["follow_ups"] = [dict(r) for r in cur.fetchall()]
    return out


def list_agent_decisions(cur, user_id, limit: int = 200) -> list[dict]:
    """The user's own agent decisions, newest first, read from the append-only audit chain."""
    cur.execute("""SELECT seq AS audit_seq, created_at, details->>'job_ref' AS job_id,
                          replace(action, 'agent.decision_', '') AS decision,
                          (details->>'score')::int AS score, details->>'band' AS band
                     FROM audit_events
                    WHERE org_id = app_current_org() AND actor_user_id = %s
                      AND action IN ('agent.decision_approved', 'agent.decision_declined')
                    ORDER BY seq DESC LIMIT %s""", (str(user_id), limit))
    return [dict(r) for r in cur.fetchall()]
