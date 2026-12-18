"""HTTP API, version 1.

    DATABASE_URL=... BACKEND_DEV_AUTH=1 python3 -m uvicorn backend.api.app:app --port 8000

Every tenant route resolves a Principal (user, organization, role) and runs inside
Database.tenant(org_id), so row-level security confines it to that organization. Data
of another organization answers 404, exactly like data that does not exist.

Errors always have one shape: {"error": {"code", "message", "details"}}.
Evaluations are queued (202); a worker runs them. Nothing here submits an application,
sends a message or contacts a job portal.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import logging
import os
import uuid

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from backend.app import audit, jobs, repositories as repo, services, usage
from backend.db.migrate import head_version

from . import schemas
from .auth import Authenticator, AuthConfigError, DevHeaderAuthenticator, Principal

log = logging.getLogger("backend.api")
MAX_BODY_BYTES = 1_000_000


# --- responses ------------------------------------------------------------------------

def _default(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


class JSON(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(content, default=_default, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details or {}


def error_response(status: int, code: str, message: str, details: dict | None = None) -> JSON:
    return JSON({"error": {"code": code, "message": message, "details": details or {}}}, status_code=status)


def not_found(what: str = "resource") -> ApiError:
    return ApiError(404, "not_found", f"{what} not found")


# --- request helpers -------------------------------------------------------------------

async def body(request: Request, model):
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", f"request body exceeds {MAX_BODY_BYTES} bytes")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise ApiError(415, "unsupported_media_type", "send application/json")
    try:
        data = json.loads(raw or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError(400, "invalid_json", "request body is not valid JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json", "request body must be a JSON object")
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # Field locations and messages only: never echo the submitted values back.
        fields = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"], "type": e["type"]}
                  for e in exc.errors(include_url=False, include_input=False)]
        raise ApiError(422, "validation_error", "request body is invalid", {"fields": fields}) from None


def path_uuid(request: Request, name: str) -> uuid.UUID:
    try:
        return uuid.UUID(request.path_params[name])
    except ValueError:
        raise not_found() from None


def query_int(request: Request, name: str, default: int, lo: int, hi: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(422, "validation_error", f"{name} must be an integer") from None
    if not lo <= value <= hi:
        raise ApiError(422, "validation_error", f"{name} must be between {lo} and {hi}")
    return value


# --- application ----------------------------------------------------------------------

def create_app(db, *, authenticator: Authenticator | None = None) -> Starlette:

    def principal(request: Request) -> Principal:
        if authenticator is None:
            raise ApiError(401, "unauthenticated", "authentication is not configured on this server")
        user = authenticator.user_id(request)
        if user is None:
            raise ApiError(401, "unauthenticated", "missing or invalid credentials")
        try:
            org = uuid.UUID(request.headers.get("x-organization-id", ""))
        except ValueError:
            raise ApiError(400, "organization_required", "send the X-Organization-Id header") from None
        with db.app() as cur:
            cur.execute("SELECT app_membership(%s, %s) AS role", (user, org))
            role = cur.fetchone()["role"]
        if role is None:
            raise ApiError(403, "forbidden", "not a member of this organization")
        return Principal(user_id=user, org_id=org, role=role)

    def writer(request: Request) -> Principal:
        p = principal(request)
        if not p.can_write:
            raise ApiError(403, "forbidden", "this role is read-only")
        return p

    # health ------------------------------------------------------------------------
    async def health(request):
        return JSON({"status": "ok"})

    async def ready(request):
        checks = {}
        try:
            checks["database"] = db.ping()
            version = db.schema_version()
            checks["migrations"] = version == head_version()
            checks["schema_version"] = version
        except Exception as exc:  # report, never raise: readiness is a probe
            checks["database"] = False
            checks["error"] = type(exc).__name__
        ok = bool(checks.get("database")) and bool(checks.get("migrations"))
        return JSON({"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)

    async def me(request):
        p = principal(request)
        return JSON({"user_id": p.user_id, "organization_id": p.org_id, "role": p.role})

    # candidate profiles ---------------------------------------------------------------
    async def profiles(request):
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.ProfileCreate)
            with db.tenant(p.org_id) as cur:
                row = repo.create_profile(cur, display_name=data.display_name, data=data.data,
                                          is_synthetic=data.is_synthetic, created_by=p.user_id)
                audit.append(cur, p.org_id, "profile.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="candidate_profile", target_id=row["id"],
                             details={"is_synthetic": data.is_synthetic, "fields": sorted(data.data)})
            return JSON(row, status_code=201)
        p = principal(request)
        limit, offset = query_int(request, "limit", 50, 1, 100), query_int(request, "offset", 0, 0, 100_000)
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_profiles(cur, limit=limit, offset=offset)})

    async def profile(request):
        pid = path_uuid(request, "profile_id")
        if request.method == "GET":
            p = principal(request)
            with db.tenant(p.org_id) as cur:
                row = repo.get_profile(cur, pid)
            if row is None:
                raise not_found("candidate profile")
            return JSON(row)
        p = writer(request)
        if request.method == "PATCH":
            data = await body(request, schemas.ProfileUpdate)
            with db.tenant(p.org_id) as cur:
                row = repo.update_profile(cur, pid, display_name=data.display_name, data=data.data)
                if row is not None:
                    audit.append(cur, p.org_id, "profile.updated", actor_kind="user", actor_user_id=p.user_id,
                                 target_type="candidate_profile", target_id=pid,
                                 details={"changed": [k for k in ("display_name", "data")
                                                      if getattr(data, k) is not None]})
            if row is None:
                raise not_found("candidate profile")
            return JSON(row)
        with db.tenant(p.org_id) as cur:  # DELETE
            deleted = repo.delete_profile(cur, pid)
            if deleted:
                audit.append(cur, p.org_id, "profile.deleted", actor_kind="user", actor_user_id=p.user_id,
                             target_type="candidate_profile", target_id=pid)
        if not deleted:
            raise not_found("candidate profile")
        return Response(status_code=204)

    async def resumes(request):
        pid = path_uuid(request, "profile_id")
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.ResumeCreate)
            with db.tenant(p.org_id) as cur:
                if repo.get_profile(cur, pid) is None:
                    raise not_found("candidate profile")
                row = repo.create_resume(cur, pid, filename=data.filename, media_type=data.media_type,
                                         byte_size=data.byte_size, sha256=data.sha256)
                audit.append(cur, p.org_id, "resume.registered", actor_kind="user", actor_user_id=p.user_id,
                             target_type="resume", target_id=row["id"],
                             details={"profile_id": pid, "media_type": data.media_type,
                                      "byte_size": data.byte_size})
            return JSON(row, status_code=201)
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            if repo.get_profile(cur, pid) is None:
                raise not_found("candidate profile")
            return JSON({"items": repo.list_resumes(cur, pid)})

    # job sources and postings ---------------------------------------------------------
    async def sources(request):
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.SourceCreate)
            with db.tenant(p.org_id) as cur:
                row = repo.create_source(cur, kind=data.kind, name=data.name, base_url=data.base_url)
                audit.append(cur, p.org_id, "source.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="job_source", target_id=row["id"], details={"kind": data.kind})
            return JSON(row, status_code=201)
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_sources(cur)})

    async def postings(request):
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.PostingCreate)
            with db.tenant(p.org_id) as cur:
                row, created = services.ingest_posting(
                    cur, p.org_id, raw_text=data.text, title=data.title, company=data.company,
                    location=data.location, url=data.url, source_id=data.source_id, actor_user_id=p.user_id)
            return JSON({**row, "created": created}, status_code=201 if created else 200)
        p = principal(request)
        limit, offset = query_int(request, "limit", 50, 1, 100), query_int(request, "offset", 0, 0, 100_000)
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_postings(cur, limit=limit, offset=offset)})

    async def postings_ingest(request):
        p = writer(request)
        data = await body(request, schemas.PostingCreate)
        key = request.headers.get("idempotency-key") or f"ingest:{uuid.uuid4()}"
        payload = {"raw_text": data.text, "title": data.title, "company": data.company,
                   "location": data.location, "url": data.url,
                   "source_id": str(data.source_id) if data.source_id else None}
        with db.tenant(p.org_id) as cur:
            job, created = jobs.enqueue(cur, "ingest_posting", payload=payload, idempotency_key=key[:200],
                                        created_by=p.user_id)
            if created:
                audit.append(cur, p.org_id, "job.enqueued", actor_kind="user", actor_user_id=p.user_id,
                             target_type="background_job", target_id=job["id"], details={"kind": "ingest_posting"})
        return JSON({"job": jobs.public_view(job), "created": created}, status_code=202)

    async def posting(request):
        pid = path_uuid(request, "posting_id")
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            row = repo.get_posting(cur, pid, with_text=request.query_params.get("include") == "text")
        if row is None:
            raise not_found("job posting")
        return JSON(row)

    # evaluations ----------------------------------------------------------------------
    async def evaluations(request):
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.EvaluationCreate)
            key = request.headers.get("idempotency-key") or str(uuid.uuid4())
            if len(key) > 200:
                raise ApiError(422, "validation_error", "Idempotency-Key is too long")
            with db.tenant(p.org_id) as cur:
                evaluation, job, created = services.request_evaluation(
                    cur, p.org_id, profile_id=data.profile_id, posting_id=data.posting_id,
                    allow_flagged=data.allow_flagged, budget_usd=data.budget_usd, idempotency_key=key,
                    actor_user_id=p.user_id)
            return JSON({"evaluation": evaluation, "job": jobs.public_view(job), "created": created},
                        status_code=202 if created else 200)
        p = principal(request)
        posting_id = request.query_params.get("posting_id")
        try:
            posting_uuid = uuid.UUID(posting_id) if posting_id else None
        except ValueError:
            raise ApiError(422, "validation_error", "posting_id must be a UUID") from None
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_evaluations(cur, posting_id=posting_uuid)})

    async def evaluation(request):
        eid = path_uuid(request, "evaluation_id")
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            row = repo.get_evaluation(cur, eid)
        if row is None:
            raise not_found("evaluation")
        return JSON(row)

    # applications ---------------------------------------------------------------------
    async def applications(request):
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.ApplicationCreate)
            with db.tenant(p.org_id) as cur:
                if repo.get_profile(cur, data.profile_id) is None or repo.get_posting(cur, data.posting_id) is None:
                    raise not_found("candidate profile or job posting")
                row = repo.create_application(cur, profile_id=data.profile_id, posting_id=data.posting_id,
                                              status=data.status, created_by=p.user_id)
                audit.append(cur, p.org_id, "application.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="application", target_id=row["id"], details={"status": data.status})
            return JSON(row, status_code=201)
        p = principal(request)
        status = request.query_params.get("status")
        if status is not None and status not in repo.APPLICATION_STATUSES:
            raise ApiError(422, "validation_error", "unknown status")
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_applications(cur, status=status)})

    async def application(request):
        aid = path_uuid(request, "application_id")
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            row = repo.get_application(cur, aid)
        if row is None:
            raise not_found("application")
        return JSON(row)

    async def application_events(request):
        aid = path_uuid(request, "application_id")
        if request.method == "POST":
            p = writer(request)
            data = await body(request, schemas.ApplicationEventCreate)
            if data.event_type == "status_change" and data.to_status is None:
                raise ApiError(422, "validation_error", "status_change needs to_status")
            if data.event_type == "note" and not data.note:
                raise ApiError(422, "validation_error", "note needs note text")
            with db.tenant(p.org_id) as cur:
                app_row = repo.get_application(cur, aid)
                if app_row is None:
                    raise not_found("application")
                if data.event_type == "status_change":
                    app_row = repo.change_application_status(cur, aid, to_status=data.to_status, note=data.note,
                                                             actor_user_id=p.user_id)
                    audit.append(cur, p.org_id, "application.status_changed", actor_kind="user",
                                 actor_user_id=p.user_id, target_type="application", target_id=aid,
                                 details={"to_status": data.to_status})
                else:
                    repo.add_application_event(cur, aid, event_type="note", from_status=None, to_status=None,
                                               note=data.note, actor_user_id=p.user_id)
                    audit.append(cur, p.org_id, "application.note_added", actor_kind="user",
                                 actor_user_id=p.user_id, target_type="application", target_id=aid)
                events = repo.list_application_events(cur, aid)
            return JSON({"application": app_row, "events": events}, status_code=201)
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            if repo.get_application(cur, aid) is None:
                raise not_found("application")
            return JSON({"items": repo.list_application_events(cur, aid)})

    # jobs, usage, audit ---------------------------------------------------------------
    async def job(request):
        jid = path_uuid(request, "job_id")
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            row = jobs.get_job(cur, jid)
        if row is None:
            raise not_found("job")
        return JSON(jobs.public_view(row))

    async def usage_summary(request):
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            summary = usage.month_summary(cur, usage.org_monthly_limit(cur))
            records = usage.list_records(cur, limit=query_int(request, "limit", 50, 1, 200))
        return JSON({"summary": summary, "records": records})

    async def usage_reconcile(request):
        p = principal(request)
        if not p.is_admin:
            raise ApiError(403, "forbidden", "only an owner or admin can reconcile usage")
        uid = path_uuid(request, "usage_id")
        data = await body(request, schemas.UsageReconcile)
        with db.tenant(p.org_id) as cur:
            row = usage.reconcile(cur, uid, data.actual_usd)
            if row is not None:
                audit.append(cur, p.org_id, "usage.reconciled", actor_kind="user", actor_user_id=p.user_id,
                             target_type="usage_record", target_id=uid, details={"actual_usd": data.actual_usd})
        if row is None:
            raise not_found("open usage reservation")
        return JSON(row)

    async def audit_events(request):
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            return JSON({"items": repo.list_audit_events(cur, limit=query_int(request, "limit", 100, 1, 500),
                                                         after_seq=query_int(request, "after_seq", 0, 0, 10**12))})

    async def audit_verify(request):
        p = principal(request)
        with db.tenant(p.org_id) as cur:
            return JSON(audit.verify(cur, p.org_id))

    v1 = "/api/v1"
    routes = [
        Route(f"{v1}/health", health, methods=["GET"]),
        Route(f"{v1}/ready", ready, methods=["GET"]),
        Route(f"{v1}/me", me, methods=["GET"]),
        Route(f"{v1}/candidate-profiles", profiles, methods=["GET", "POST"]),
        Route(f"{v1}/candidate-profiles/{{profile_id}}", profile, methods=["GET", "PATCH", "DELETE"]),
        Route(f"{v1}/candidate-profiles/{{profile_id}}/resumes", resumes, methods=["GET", "POST"]),
        Route(f"{v1}/job-sources", sources, methods=["GET", "POST"]),
        Route(f"{v1}/job-postings", postings, methods=["GET", "POST"]),
        Route(f"{v1}/job-postings/ingest", postings_ingest, methods=["POST"]),
        Route(f"{v1}/job-postings/{{posting_id}}", posting, methods=["GET"]),
        Route(f"{v1}/evaluations", evaluations, methods=["GET", "POST"]),
        Route(f"{v1}/evaluations/{{evaluation_id}}", evaluation, methods=["GET"]),
        Route(f"{v1}/applications", applications, methods=["GET", "POST"]),
        Route(f"{v1}/applications/{{application_id}}", application, methods=["GET"]),
        Route(f"{v1}/applications/{{application_id}}/events", application_events, methods=["GET", "POST"]),
        Route(f"{v1}/jobs/{{job_id}}", job, methods=["GET"]),
        Route(f"{v1}/usage", usage_summary, methods=["GET"]),
        Route(f"{v1}/usage/{{usage_id}}/reconcile", usage_reconcile, methods=["POST"]),
        Route(f"{v1}/audit-events", audit_events, methods=["GET"]),
        Route(f"{v1}/audit-events/verify", audit_verify, methods=["GET"]),
    ]

    async def on_api_error(request, exc: ApiError):
        return error_response(exc.status, exc.code, exc.message, exc.details)

    async def on_service_error(request, exc: services.ServiceError):
        return error_response(exc.status, exc.code, str(exc), exc.details)

    async def on_http_error(request, exc: HTTPException):
        codes = {404: "not_found", 405: "method_not_allowed"}
        return error_response(exc.status_code, codes.get(exc.status_code, "http_error"),
                              str(exc.detail) if exc.detail else "request failed")

    async def on_unexpected(request, exc: Exception):
        import psycopg2.errors  # noqa: PLC0415
        if isinstance(exc, psycopg2.errors.UniqueViolation):
            return error_response(409, "conflict", "a record with these values already exists")
        if isinstance(exc, (psycopg2.errors.CheckViolation, psycopg2.errors.ForeignKeyViolation)):
            return error_response(422, "constraint_violation", "the request breaks a data constraint")
        # Log the type only: messages can quote request data.
        log.error("unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path)
        return error_response(500, "internal_error", "internal server error")

    return Starlette(routes=routes, exception_handlers={
        ApiError: on_api_error, services.ServiceError: on_service_error, HTTPException: on_http_error,
        Exception: on_unexpected})


def _from_environment() -> Starlette:  # pragma: no cover - process entry point
    from backend.db import migrate as _m  # noqa: F401,PLC0415
    from backend.app.db import Database  # noqa: PLC0415
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    authenticator = None
    if os.environ.get("BACKEND_DEV_AUTH") == "1":
        try:
            authenticator = DevHeaderAuthenticator()
        except AuthConfigError as exc:
            raise RuntimeError(str(exc)) from None
    return create_app(Database(url), authenticator=authenticator)


def __getattr__(name):  # `uvicorn backend.api.app:app` builds the app on first access
    if name == "app":
        return _from_environment()
    raise AttributeError(name)
