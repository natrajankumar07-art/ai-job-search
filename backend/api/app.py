"""HTTP API, version 1.

    BACKEND_ENV=development BACKEND_DEV_AUTH=1 APP_DATABASE_URL=... AUTH_DATABASE_URL=... \
        python3 -m uvicorn backend.api.app:app --port 8000

Every tenant route resolves a Principal (user, organization, role) and runs inside
Database.tenant(org_id, session grant), so row-level security confines it to that organization. Data
of another organization answers 404, exactly like data that does not exist.

Errors always have one shape: {"error": {"code", "message", "details"}}.
Evaluations are queued (202); a worker runs them. Nothing here submits an application,
sends a message or contacts a job portal.
"""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from pathlib import Path

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from backend.app import audit, discovery, jobs, mailer as mail, matching, repositories as repo, services, usage
from backend.app.db import SessionGrant, TenantRequired
from backend.app.environment import backend_environment, is_local
from backend.db.migrate import head_version
from dashboard import agent as job_agent

from . import schemas
from .auth import (Authenticator, AuthConfigError, DevHeaderAuthenticator, Principal,
                   OIDCAuthenticator, PostgresLoginLimiter, SessionAuthenticator, hash_password, verify_password,
                   new_session_token, session_digest, require_csrf, trusted_web_origin)

log = logging.getLogger("backend.api")
MAX_BODY_BYTES = 1_000_000
DISCOVERY_PAUSE = 10  # seconds between an organization's discovery runs
# Registration throttles, through the same PostgreSQL limiter as login: per address and
# per client address within an hour, and a daily ceiling for the whole service that keeps
# the email provider's free quota (Resend: 100 a day) from being exhausted by one sender.
REGISTER_PER_ACCOUNT = (5, 3600)
REGISTER_PER_IP = (20, 3600)
REGISTER_DAILY_DEFAULT = 90


def public_base_url(value, environment):
    """BACKEND_PUBLIC_URL: the API's own origin, used in verification links. One exact
    scheme://host[:port], HTTPS outside development and test."""
    from urllib.parse import urlsplit  # noqa: PLC0415
    value = (value or "").strip().rstrip("/")
    if not value:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc
            or value.lower() != f"{parsed.scheme}://{parsed.netloc}".lower()):
        raise AuthConfigError("BACKEND_PUBLIC_URL must be one exact origin such as https://api.example.com")
    if parsed.scheme != "https" and not is_local(environment):
        raise AuthConfigError("BACKEND_PUBLIC_URL must use https")
    return value


# The page a verification link opens. The token travels in the URL fragment, which
# browsers never send to a server, so it stays out of access logs and Referer headers;
# the page posts it to /auth/activate only when the person presses the button, so a mail
# scanner that opens links activates nothing.
_VERIFY_STYLE = ("body{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;"
                 "line-height:1.5;color:#1a1a1a}button{font:inherit;padding:.6rem 1.2rem;cursor:pointer}")
_VERIFY_SCRIPT = (
    "(function(){var p=new URLSearchParams(location.hash.slice(1)),t=p.get('token'),"
    "b=document.getElementById('go'),m=document.getElementById('msg');"
    "history.replaceState(null,'',location.pathname);"
    "if(!t){m.textContent='This link is incomplete. Open the link from your email again.';b.hidden=true;return;}"
    "b.addEventListener('click',function(){b.disabled=true;m.textContent='Confirming...';"
    "var h={'Content-Type':'application/json'},c=document.cookie.match(/(?:^|; )csrf_token=([^;]*)/);"
    "if(c){h['X-CSRF-Token']=decodeURIComponent(c[1]);}"
    "fetch('activate',{method:'POST',headers:h,credentials:'same-origin',body:JSON.stringify({token:t})})"
    ".then(function(r){m.textContent=r.ok?'Your email address is confirmed and your account is active. "
    "You can sign in now.':'This link is invalid or has expired. Register again with the same address "
    "to receive a new link.';b.hidden=true;})"
    ".catch(function(){m.textContent='The service could not be reached. Try again.';b.disabled=false;});});})();")
_VERIFY_HTML = ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<meta name=\"robots\" content=\"noindex\"><title>Confirm your email</title>"
                f"<style>{_VERIFY_STYLE}</style></head><body><h1>Confirm your email address</h1>"
                "<p id=\"msg\">Press the button to activate your account.</p>"
                "<button id=\"go\" type=\"button\">Confirm my email address</button>"
                f"<script>{_VERIFY_SCRIPT}</script></body></html>")


def _csp_hash(source: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(source.encode("utf-8")).digest()).decode() + "'"


VERIFY_HEADERS = {
    "Content-Security-Policy": (f"default-src 'none'; script-src {_csp_hash(_VERIFY_SCRIPT)}; "
                                f"style-src {_csp_hash(_VERIFY_STYLE)}; connect-src 'self'; base-uri 'none'; "
                                "form-action 'none'; frame-ancestors 'none'"),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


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

def create_app(db, *, authenticator: Authenticator | None = None, environment: str | None = None,
               password_registration: bool | None = None, web_origin: str | None = None,
               ai_evaluation: bool | None = None, fetch_json=discovery.fetch_json,
               mailer=None, public_url: str | None = None) -> Starlette:
    # Resolved once, explicitly: a missing BACKEND_ENV refuses to build the app.
    environment = backend_environment({"BACKEND_ENV": environment} if environment else None)
    production = environment == "production"
    if password_registration is None:
        password_registration = os.environ.get("BACKEND_PASSWORD_REGISTRATION") == "1"
    public_url = public_base_url(os.environ.get("BACKEND_PUBLIC_URL") if public_url is None else public_url,
                                 environment)
    # Password self-registration needs an explicit opt-in everywhere. Outside development
    # and test it also needs a configured mailer and the API's public URL, so that every
    # account is activated only through a link delivered to its own address.
    password_registration = bool(password_registration) and (
        is_local(environment) or (mailer is not None and public_url is not None))
    register_daily = int(os.environ.get("BACKEND_REGISTRATION_DAILY_LIMIT") or REGISTER_DAILY_DEFAULT)
    # Only says whether a worker with a model provider is expected to be running; it starts nothing.
    if ai_evaluation is None:
        ai_evaluation = os.environ.get("BACKEND_AI_EVALUATION") == "1"
    web_origin = trusted_web_origin(os.environ.get("BACKEND_WEB_ORIGIN") if web_origin is None else web_origin,
                                    environment)
    login_limiter = PostgresLoginLimiter(db)
    account_limiter = PostgresLoginLimiter(db, *REGISTER_PER_ACCOUNT)
    ip_limiter = PostgresLoginLimiter(db, *REGISTER_PER_IP)
    daily_limiter = PostgresLoginLimiter(db, register_daily, 86400)
    dummy_hash = hash_password("not-a-real-password")
    oidc = authenticator if isinstance(authenticator, OIDCAuthenticator) else None

    def issue_cookies(response, token, csrf):
        secure = production
        response.set_cookie("session", token, httponly=True, secure=secure, samesite="lax", path="/api/v1", max_age=43200)
        response.set_cookie("csrf_token", csrf, httponly=False, secure=secure, samesite="lax", path="/api/v1", max_age=43200)
        return response

    def rate_key(secret: str, label: str) -> str:
        return hmac.new(secret.encode(), label.encode(), hashlib.sha256).hexdigest()

    def verification_link(token: str) -> str:
        return f"{public_url}{v1}/auth/verify#token={token}"

    async def register(request):
        if not password_registration:
            raise ApiError(503, "registration_unavailable", "password registration requires a configured verification email provider")
        data = await body(request, schemas.Register)
        email = data.email.strip().lower()
        client_ip = request.client.host if request.client else "unknown"
        rate_secret = os.environ.get("BACKEND_RATE_LIMIT_SECRET", "development-only-rate-limit-secret")
        try:
            allowed = (account_limiter.allow((rate_key(rate_secret, "register-account:" + email),))
                       and ip_limiter.allow((rate_key(rate_secret, "register-ip:" + client_ip),))
                       and daily_limiter.allow((rate_key(rate_secret, "register-daily"),)))
        except Exception as exc:
            log.error("registration rate-limit storage failure: %s", type(exc).__name__)
            raise ApiError(503, "registration_unavailable", "registration is temporarily unavailable") from None
        if not allowed:
            raise ApiError(429, "rate_limited", "too many registration attempts; try again later")
        import psycopg.errors  # noqa: PLC0415
        activation = new_session_token()
        password_hash = hash_password(data.password)
        try:
            # The account and its link are committed only if the email was accepted for
            # delivery: a failed send leaves nothing behind, and the address can register again.
            with db.auth() as cur:
                cur.execute("SELECT auth_register_pending(%s,%s,%s,%s)",
                            (email, data.display_name, password_hash, session_digest(activation)))
                if mailer is not None:
                    mailer.send(mail.verification_message(email, data.display_name, verification_link(activation)))
        except psycopg.errors.UniqueViolation:
            # The address is taken. A never-verified account gets a fresh link (its earlier
            # links stop working; the password chosen first is kept); an active one gets a
            # notice. Both send one email, so timing and the answer match a new address.
            reissue = new_session_token()
            try:
                with db.auth() as cur:
                    cur.execute("SELECT auth_reissue_activation(%s,%s) AS reissued", (email, session_digest(reissue)))
                    reissued = cur.fetchone()["reissued"]
                    if mailer is not None:
                        mailer.send(mail.verification_message(email, None, verification_link(reissue)) if reissued
                                    else mail.already_registered_message(email))
            except mail.MailError:
                raise ApiError(503, "email_unavailable", "the verification email could not be sent; try again later") from None
        except mail.MailError:
            raise ApiError(503, "email_unavailable", "the verification email could not be sent; try again later") from None
        # Same status and body for new and existing addresses. Never return account ids or tokens.
        return JSON({"status": "accepted"}, status_code=202)

    async def verify_page(request):
        return Response(_VERIFY_HTML, media_type="text/html; charset=utf-8", headers=VERIFY_HEADERS)

    async def activate(request):
        data = await body(request, schemas.Activate)
        with db.auth() as cur:
            cur.execute("SELECT auth_activate(%s) AS activated", (session_digest(data.token),))
            org = cur.fetchone()["activated"]
        if not org:
            raise ApiError(400, "activation_invalid", "activation token is invalid or expired")
        return JSON({"status": "activated", "organization_id": org})

    async def login(request):
        data = await body(request, schemas.Login)
        client_ip = request.client.host if request.client else "unknown"
        rate_secret = os.environ.get("BACKEND_RATE_LIMIT_SECRET", "development-only-rate-limit-secret")
        email_key = hmac.new(rate_secret.encode(), ("account:" + data.email.strip().lower()).encode(), hashlib.sha256).hexdigest()
        ip_key = hmac.new(rate_secret.encode(), ("ip:" + client_ip).encode(), hashlib.sha256).hexdigest()
        try:
            allowed = login_limiter.allow((email_key, ip_key))
        except Exception as exc:
            log.error("login rate-limit storage failure: %s", type(exc).__name__)
            raise ApiError(503, "authentication_unavailable", "authentication is temporarily unavailable") from None
        if not allowed:
            raise ApiError(429, "rate_limited", "too many login attempts")
        with db.auth() as cur:
            cur.execute("SELECT * FROM auth_lookup(%s)", (data.email,))
            row = cur.fetchone()
        encoded = row["password_hash"] if row else dummy_hash
        valid = verify_password(encoded, data.password)
        if not row or not valid or row["status"] != "active":
            raise ApiError(401, "invalid_credentials", "email or password is incorrect")
        token, csrf = new_session_token(), new_session_token()
        previous = request.cookies.get("session")
        with db.auth() as cur:
            cur.execute("SELECT auth_create_session(%s,%s,%s,now()+interval '12 hours') AS ok",
                        (row["user_id"], session_digest(token), session_digest(csrf)))
            if not cur.fetchone()["ok"]:
                raise ApiError(401, "invalid_credentials", "email or password is incorrect")
            if previous:
                previous_hash = session_digest(previous)
                cur.execute("SELECT auth_session_user(%s) AS user_id", (previous_hash,))
                old_user = cur.fetchone()["user_id"]
                if old_user:
                    cur.execute("SELECT auth_revoke_session(%s,%s)", (previous_hash, old_user))
            cur.execute("SELECT * FROM auth_user_orgs(%s)", (row["user_id"],))
            organizations = [dict(item) for item in cur.fetchall()]
        return issue_cookies(JSON({"user_id": row["user_id"], "organizations": organizations}), token, csrf)

    async def csrf(request):
        # A page on the website origin cannot read this host's csrf_token cookie, so it asks
        # for it. Only same-origin pages and the CORS-approved origin can read the answer.
        session, token = request.cookies.get("session", ""), request.cookies.get("csrf_token", "")
        with db.auth() as cur:
            cur.execute("SELECT auth_session_csrf(%s,%s) AS valid", (session_digest(session), session_digest(token)))
            valid = cur.fetchone()["valid"]
        if not valid:
            # The website cannot read or clear these cookies itself. Left in place, those of a revoked session
            # would make the CSRF guard refuse the next sign-in. A live session's cookies are never touched.
            response = error_response(401, "unauthenticated", "missing or invalid credentials")
            with db.auth() as cur:
                cur.execute("SELECT auth_session_user(%s) AS user_id", (session_digest(session),))
                live = cur.fetchone()["user_id"]
            if session and not live:
                response.delete_cookie("session", path="/api/v1")
                response.delete_cookie("csrf_token", path="/api/v1")
            return response
        return JSON({"csrf_token": token}, headers={"Cache-Control": "no-store"})

    async def logout(request):
        token = request.cookies.get("session")
        if token:
            try:
                require_csrf(request, web_origin)
            except AuthConfigError:
                raise ApiError(403, "csrf_failed", "request could not be verified") from None
            with db.auth() as cur:
                token_hash = session_digest(token)
                cur.execute("SELECT auth_session_user(%s) AS user_id", (token_hash,))
                user = cur.fetchone()["user_id"]
                if user:
                    cur.execute("SELECT auth_revoke_session(%s,%s)", (token_hash, user))
        response = JSON({"status": "logged_out"})
        response.delete_cookie("session", path="/api/v1")
        response.delete_cookie("csrf_token", path="/api/v1")
        return response

    async def oidc_start(request):
        if oidc is None:
            raise ApiError(404, "not_found", "identity provider is not configured")
        state, nonce, verifier, browser = (new_session_token(), new_session_token(),
                                             new_session_token(), new_session_token())
        with db.auth() as cur:
            cur.execute("SELECT auth_store_oidc_state(%s,%s,%s,%s)",
                        (session_digest(state), nonce, verifier, session_digest(browser)))
        secure = production
        response = RedirectResponse(oidc.authorization_url(state, nonce, verifier), status_code=302)
        response.set_cookie("oidc_browser", browser, httponly=True, secure=secure,
                            samesite="lax", path="/api/v1/auth/oidc", max_age=600)
        return response

    async def oidc_callback(request):
        if oidc is None:
            raise ApiError(404, "not_found", "identity provider is not configured")
        state, code = request.query_params.get("state"), request.query_params.get("code")
        browser = request.cookies.get("oidc_browser")
        if not state or not code or not browser:
            raise ApiError(400, "oidc_callback_invalid", "identity response could not be verified")
        with db.auth() as cur:
            cur.execute("SELECT * FROM auth_consume_oidc_state(%s,%s)",
                        (session_digest(state), session_digest(browser)))
            state_row = cur.fetchone()
        if not state_row:
            raise ApiError(400, "oidc_callback_invalid", "identity response could not be verified")
        nonce, verifier = state_row["nonce"], state_row["code_verifier"]
        try:
            claims = await oidc.validate_callback(code, verifier)
        except AuthConfigError:
            raise ApiError(401, "oidc_identity_invalid", "identity response could not be verified") from None
        email = claims.get("email")
        if (not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"], nonce)
                or not claims.get("sub") or claims.get("email_verified") is not True
                or not isinstance(email, str) or "@" not in email):
            raise ApiError(401, "oidc_identity_invalid", "identity response could not be verified")
        token, csrf = new_session_token(), new_session_token()
        import psycopg  # noqa: PLC0415
        try:
            with db.auth() as cur:
                cur.execute("SELECT user_id FROM auth_oidc_identity(%s,%s,%s,%s)",
                            (oidc.issuer, claims["sub"], email, claims.get("name", "")))
                user = cur.fetchone()["user_id"]
        except psycopg.IntegrityError:
            user = None  # a concurrent registration of the same address
        if user is None:
            # An address that belongs to another account answers exactly like any other
            # unverifiable identity response: no account-existence signal, no linking.
            raise ApiError(401, "oidc_identity_invalid", "identity response could not be verified")
        with db.auth() as cur:
            cur.execute("SELECT auth_create_session(%s,%s,%s,now()+interval '12 hours') AS ok",
                        (user, session_digest(token), session_digest(csrf)))
            if not cur.fetchone()["ok"]:
                raise ApiError(401, "oidc_identity_invalid", "identity response could not be verified")
            previous = request.cookies.get("session")
            if previous:
                previous_hash = session_digest(previous)
                cur.execute("SELECT auth_session_user(%s) AS user_id", (previous_hash,))
                old_user = cur.fetchone()["user_id"]
                if old_user:
                    cur.execute("SELECT auth_revoke_session(%s,%s)", (previous_hash, old_user))
        with db.auth() as cur:
            cur.execute("SELECT * FROM auth_user_orgs(%s)", (user,))
            organizations = [dict(item) for item in cur.fetchall()]
        response = issue_cookies(JSON({"user_id": user, "organizations": organizations}), token, csrf)
        response.delete_cookie("oidc_browser", path="/api/v1/auth/oidc")
        return response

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
        with db.auth() as cur:
            cur.execute("SELECT app_membership(%s, %s) AS role", (user, org))
            role = cur.fetchone()["role"]
            cur.execute("SELECT app_org_app_role(%s,%s) AS role, app_is_platform_admin(%s) AS platform_admin",
                        (user, org, user))
            role_row = cur.fetchone()
            if role is not None and isinstance(authenticator, DevHeaderAuthenticator):
                # Development only (the authenticator refuses production): a short-lived
                # real session, so even local tenant access is session-bound. PostgreSQL
                # has no session-less tenant capability in any environment.
                session_hash = session_digest(new_session_token())
                cur.execute("SELECT auth_create_session(%s,%s,%s,now()+interval '5 minutes') AS ok",
                            (user, session_hash, session_digest(new_session_token())))
                if not cur.fetchone()["ok"]:
                    role = None
                request.state.auth_session_hash = session_hash
        if role is None:
            raise ApiError(403, "forbidden", "not a member of this organization")
        session_hash = getattr(request.state, "auth_session_hash", "")
        if not session_hash:
            raise ApiError(403, "forbidden", "tenant access could not be verified")
        return Principal(user_id=user, org_id=org, role=role,
                         app_role=role_row["role"], is_platform_admin=role_row["platform_admin"],
                         tenant_grant=SessionGrant(session_hash=session_hash, org_id=org))

    def reader(request: Request, roles) -> Principal:
        p = principal(request)
        if not p.is_platform_admin and p.app_role != "legacy" and p.app_role not in roles:
            raise ApiError(403, "forbidden", "this role cannot access this resource")
        return p

    def writer(request: Request, roles=None) -> Principal:
        p = principal(request)
        if not p.can_write:
            raise ApiError(403, "forbidden", "this role is read-only")
        if roles is not None and p.app_role != "legacy" and p.app_role not in roles:
            raise ApiError(403, "forbidden", "this role cannot modify this resource")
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
        return JSON({"user_id": p.user_id, "organization_id": p.org_id,
                     "role": p.role, "application_role": p.app_role,
                     "membership_role": p.role,
                     "platform_admin": p.is_platform_admin})

    async def auth_organizations(request):
        user = authenticator.user_id(request) if authenticator else None
        if user is None:
            raise ApiError(401, "unauthenticated", "missing or invalid credentials")
        with db.auth() as cur:
            cur.execute("SELECT * FROM auth_user_orgs(%s)", (user,))
            organizations = [dict(row) for row in cur.fetchall()]
        return JSON({"items": organizations})

    async def platform_status(request):
        user = authenticator.user_id(request) if authenticator else None
        if user is None:
            raise ApiError(401, "unauthenticated", "missing or invalid credentials")
        with db.auth() as cur:
            cur.execute("SELECT app_is_platform_admin(%s) AS allowed", (user,))
            allowed = cur.fetchone()["allowed"]
        if not allowed:
            raise ApiError(403, "forbidden", "platform administrator role required")
        return JSON({"user_id": user, "role": "platform_admin"})

    async def platform_account_status(request):
        user = authenticator.user_id(request) if authenticator else None
        if user is None:
            raise ApiError(401, "unauthenticated", "missing or invalid credentials")
        with db.auth() as cur:
            cur.execute("SELECT app_is_platform_admin(%s) AS allowed", (user,))
            if not cur.fetchone()["allowed"]:
                raise ApiError(403, "forbidden", "platform administrator role required")
        data = await body(request, schemas.AccountStatusUpdate)
        target = path_uuid(request, "user_id")
        with db.auth() as cur:
            cur.execute("SELECT auth_set_account_status(%s,%s,%s) AS changed", (user, target, data.status))
            changed = cur.fetchone()["changed"]
        if not changed:
            raise not_found("user")
        return JSON({"user_id": target, "status": data.status})

    async def member_role(request):
        p = reader(request, {"organization_admin"})
        if p.app_role != "organization_admin" or p.role not in {"owner", "admin"}:
            raise ApiError(403, "forbidden", "organization administrator role required")
        org = path_uuid(request, "org_id")
        if org != p.org_id:
            raise ApiError(403, "forbidden", "organization membership required")
        target = path_uuid(request, "user_id")
        data = await body(request, schemas.RoleUpdate)
        with db.auth() as cur:
            cur.execute("SELECT auth_set_org_role(%s,%s,%s,%s) AS changed", (p.user_id, p.org_id, target, data.role))
            changed = cur.fetchone()["changed"]
        if not changed:
            raise not_found("organization member")
        return JSON({"user_id": target, "organization_id": org, "role": data.role})

    # candidate profiles ---------------------------------------------------------------
    async def profiles(request):
        if request.method == "POST":
            p = writer(request, {"candidate", "organization_admin"})
            data = await body(request, schemas.ProfileCreate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                row = repo.create_profile(cur, display_name=data.display_name, data=data.data,
                                          is_synthetic=data.is_synthetic, created_by=p.user_id)
                audit.append(cur, p.org_id, "profile.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="candidate_profile", target_id=row["id"],
                             details={"is_synthetic": data.is_synthetic, "fields": sorted(data.data)})
            return JSON(row, status_code=201)
        p = reader(request, {"candidate", "organization_admin"})
        limit, offset = query_int(request, "limit", 50, 1, 100), query_int(request, "offset", 0, 0, 100_000)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_profiles(cur, owner=p.user_id, limit=limit, offset=offset)})

    async def profile(request):
        pid = path_uuid(request, "profile_id")
        if request.method == "GET":
            p = reader(request, {"candidate", "organization_admin"})
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                row = repo.get_profile(cur, pid, owner=p.user_id)
            if row is None:
                raise not_found("candidate profile")
            return JSON(row)
        p = writer(request, {"candidate", "organization_admin"})
        if request.method == "PATCH":
            data = await body(request, schemas.ProfileUpdate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                row = repo.update_profile(cur, pid, display_name=data.display_name, data=data.data,
                                          owner=p.user_id)
                if row is not None:
                    audit.append(cur, p.org_id, "profile.updated", actor_kind="user", actor_user_id=p.user_id,
                                 target_type="candidate_profile", target_id=pid,
                                 details={"changed": [k for k in ("display_name", "data")
                                                      if getattr(data, k) is not None]})
            if row is None:
                raise not_found("candidate profile")
            return JSON(row)
        with db.tenant(p.org_id, p.tenant_grant) as cur:  # DELETE
            deleted = repo.delete_profile(cur, pid, owner=p.user_id)
            if deleted:
                audit.append(cur, p.org_id, "profile.deleted", actor_kind="user", actor_user_id=p.user_id,
                             target_type="candidate_profile", target_id=pid)
        if not deleted:
            raise not_found("candidate profile")
        return Response(status_code=204)

    async def resumes(request):
        pid = path_uuid(request, "profile_id")
        if request.method == "POST":
            p = writer(request, {"candidate", "organization_admin"})
            data = await body(request, schemas.ResumeCreate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                if repo.get_profile(cur, pid, owner=p.user_id) is None:
                    raise not_found("candidate profile")
                row = repo.create_resume(cur, pid, filename=data.filename, media_type=data.media_type,
                                         byte_size=data.byte_size, sha256=data.sha256)
                audit.append(cur, p.org_id, "resume.registered", actor_kind="user", actor_user_id=p.user_id,
                             target_type="resume", target_id=row["id"],
                             details={"profile_id": pid, "media_type": data.media_type,
                                      "byte_size": data.byte_size})
            return JSON(row, status_code=201)
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            if repo.get_profile(cur, pid, owner=p.user_id) is None:
                raise not_found("candidate profile")
            return JSON({"items": repo.list_resumes(cur, pid)})

    # job sources and postings ---------------------------------------------------------
    async def sources(request):
        if request.method == "POST":
            p = writer(request, {"recruiter", "organization_admin"})
            data = await body(request, schemas.SourceCreate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                row = repo.create_source(cur, kind=data.kind, name=data.name, base_url=data.base_url)
                audit.append(cur, p.org_id, "source.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="job_source", target_id=row["id"], details={"kind": data.kind})
            return JSON(row, status_code=201)
        p = reader(request, {"candidate", "recruiter", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_sources(cur)})

    async def postings(request):
        if request.method == "POST":
            p = writer(request, {"recruiter", "organization_admin"})
            data = await body(request, schemas.PostingCreate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                row, created = services.ingest_posting(
                    cur, p.org_id, raw_text=data.text, title=data.title, company=data.company,
                    location=data.location, url=data.url, source_id=data.source_id, actor_user_id=p.user_id)
            return JSON({**row, "created": created}, status_code=201 if created else 200)
        p = reader(request, {"candidate", "recruiter", "organization_admin"})
        limit, offset = query_int(request, "limit", 50, 1, 100), query_int(request, "offset", 0, 0, 100_000)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_postings(cur, limit=limit, offset=offset)})

    async def postings_ingest(request):
        p = writer(request, {"recruiter", "organization_admin"})
        data = await body(request, schemas.PostingCreate)
        key = request.headers.get("idempotency-key") or f"ingest:{uuid.uuid4()}"
        payload = {"raw_text": data.text, "title": data.title, "company": data.company,
                   "location": data.location, "url": data.url,
                   "source_id": str(data.source_id) if data.source_id else None}
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            job, created = jobs.enqueue(cur, "ingest_posting", payload=payload, idempotency_key=key[:200],
                                        created_by=p.user_id)
            if created:
                audit.append(cur, p.org_id, "job.enqueued", actor_kind="user", actor_user_id=p.user_id,
                             target_type="background_job", target_id=job["id"], details={"kind": "ingest_posting"})
        return JSON({"job": jobs.public_view(job), "created": created}, status_code=202)

    async def posting(request):
        pid = path_uuid(request, "posting_id")
        p = reader(request, {"candidate", "recruiter", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row = repo.get_posting(cur, pid, with_text=request.query_params.get("include") == "text")
        if row is None:
            raise not_found("job posting")
        return JSON(row)

    # evaluations ----------------------------------------------------------------------
    async def evaluations(request):
        if request.method == "POST":
            p = writer(request, {"candidate", "organization_admin"})
            data = await body(request, schemas.EvaluationCreate)
            key = request.headers.get("idempotency-key") or str(uuid.uuid4())
            if len(key) > 160:  # stored with the user's id in front, 200 at most
                raise ApiError(422, "validation_error", "Idempotency-Key is too long")
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                evaluation, job, created = services.request_evaluation(
                    cur, p.org_id, profile_id=data.profile_id, posting_id=data.posting_id,
                    allow_flagged=data.allow_flagged, budget_usd=data.budget_usd, idempotency_key=key,
                    actor_user_id=p.user_id)
            return JSON({"evaluation": evaluation, "job": jobs.public_view(job), "created": created},
                        status_code=202 if created else 200)
        p = reader(request, {"candidate", "organization_admin"})
        posting_id = request.query_params.get("posting_id")
        try:
            posting_uuid = uuid.UUID(posting_id) if posting_id else None
        except ValueError:
            raise ApiError(422, "validation_error", "posting_id must be a UUID") from None
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_evaluations(cur, owner=p.user_id, posting_id=posting_uuid)})

    async def evaluation(request):
        eid = path_uuid(request, "evaluation_id")
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row = repo.get_evaluation(cur, eid, owner=p.user_id)
        if row is None:
            raise not_found("evaluation")
        return JSON(row)

    # applications ---------------------------------------------------------------------
    async def applications(request):
        if request.method == "POST":
            p = writer(request, {"candidate", "organization_admin"})
            data = await body(request, schemas.ApplicationCreate)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                if repo.get_profile(cur, data.profile_id, owner=p.user_id) is None \
                        or repo.get_posting(cur, data.posting_id) is None:
                    raise not_found("candidate profile or job posting")
                row = repo.create_application(cur, profile_id=data.profile_id, posting_id=data.posting_id,
                                              status=data.status, created_by=p.user_id)
                audit.append(cur, p.org_id, "application.created", actor_kind="user", actor_user_id=p.user_id,
                             target_type="application", target_id=row["id"],
                             details={"status": data.status, "user_approved": True,
                                      "profile_id": str(data.profile_id), "posting_id": str(data.posting_id)})
            return JSON(row, status_code=201)
        p = reader(request, {"candidate", "organization_admin"})
        status = request.query_params.get("status")
        if status is not None and status not in repo.APPLICATION_STATUSES:
            raise ApiError(422, "validation_error", "unknown status")
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_applications(cur, owner=p.user_id, status=status)})

    async def application(request):
        aid = path_uuid(request, "application_id")
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row = repo.get_application(cur, aid, owner=p.user_id)
        if row is None:
            raise not_found("application")
        return JSON(row)

    async def application_events(request):
        aid = path_uuid(request, "application_id")
        if request.method == "POST":
            p = writer(request, {"candidate", "organization_admin"})
            data = await body(request, schemas.ApplicationEventCreate)
            if data.event_type == "status_change" and data.to_status is None:
                raise ApiError(422, "validation_error", "status_change needs to_status")
            if data.event_type == "note" and not data.note:
                raise ApiError(422, "validation_error", "note needs note text")
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                app_row = repo.get_application(cur, aid, owner=p.user_id)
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
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            if repo.get_application(cur, aid, owner=p.user_id) is None:
                raise not_found("application")
            return JSON({"items": repo.list_application_events(cur, aid)})

    # jobs, usage, audit ---------------------------------------------------------------
    async def job(request):
        jid = path_uuid(request, "job_id")
        p = reader(request, {"candidate", "recruiter", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row = jobs.get_job(cur, jid, owner=p.user_id)
        if row is None:
            raise not_found("job")
        return JSON(jobs.public_view(row))

    async def usage_summary(request):
        p = reader(request, {"organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            summary = usage.month_summary(cur, usage.org_monthly_limit(cur))
            records = usage.list_records(cur, limit=query_int(request, "limit", 50, 1, 200))
        return JSON({"summary": summary, "records": records})

    async def usage_reconcile(request):
        p = reader(request, {"organization_admin"})
        if not p.is_admin:
            raise ApiError(403, "forbidden", "only an owner or admin can reconcile usage")
        uid = path_uuid(request, "usage_id")
        data = await body(request, schemas.UsageReconcile)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row = usage.reconcile(cur, uid, data.actual_usd)
            if row is not None:
                audit.append(cur, p.org_id, "usage.reconciled", actor_kind="user", actor_user_id=p.user_id,
                             target_type="usage_record", target_id=uid, details={"actual_usd": data.actual_usd})
        if row is None:
            raise not_found("open usage reservation")
        return JSON(row)

    # job-search agent (Phase 4) ----------------------------------------------------
    # dashboard/agent.py does all parsing, matching and scoring, against the signed-in user's own
    # saved profile. Its jobs are synthetic, no LLM is called, and an approval is simulated: only
    # the decision is stored.

    AGENT_NOTICE = {"synthetic_data": True, "llm_used": False, "actions_simulated": True}

    def own_profile(cur, p):
        """The caller's own profile row and its scoring fields. Never another member's, never a stand-in."""
        row = repo.get_own_profile(cur, p.user_id)
        if row is None:
            raise ApiError(409, "profile_required", "save your candidate profile first; the agent scores jobs against it")
        fields, lacking = job_agent.profile_from(row["data"])
        if lacking:
            raise ApiError(409, "profile_required", f"your candidate profile still needs: {', '.join(lacking)}")
        return row, fields

    async def agent_runs(request):
        p = reader(request, {"candidate", "organization_admin"})
        data = await body(request, schemas.AgentRun)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row, fields = own_profile(cur, p)
        run = job_agent.run(data.goal, data.q, data.location, data.employment_type, fields)
        return JSON({**AGENT_NOTICE,
                     "profile": {**fields, **{k: row[k] for k in ("id", "display_name", "is_synthetic")}}, "method": job_agent.METHOD, "weights": job_agent.WEIGHTS,
                     "options": {"locations": job_agent.LOCATIONS, "employment_types": job_agent.EMPLOYMENT_TYPES},
                     "goal": run["goal"], "filters": {k: run[k] for k in ("q", "location", "employment_type")},
                     "priorities": {k: run["parsed"][k] for k in ("keywords", "locations", "employment_types")},
                     "exclusions": run["exclusions"], "catalogue_size": len(job_agent.JOBS),
                     "matched": run["matched"], "excluded": run["excluded"],
                     "removed": run["removed"], "shortened": run["shortened"], "widened": run["widened"],
                     "activity": [dict(zip(("step", "tool", "input", "output"), row)) for row in run["log"]],
                     "results": [{**r, "explanation": job_agent.explain(r)} for r in run["results"]]})

    # live discovery and matching -----------------------------------------------------
    async def capabilities(request):
        reader(request, {"candidate", "recruiter", "organization_admin"})
        return JSON({"ai_evaluation": bool(ai_evaluation), "submits_applications": False,
                     "boards": [{"id": k, "name": v} for k, v in discovery.BOARDS.items()],
                     "max_boards": discovery.MAX_BOARDS})

    async def discovery_runs(request):
        roles = {"candidate", "recruiter", "organization_admin"}
        if request.method == "GET":
            p = reader(request, roles)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                return JSON({"items": repo.list_discovery_runs(cur)})
        p = writer(request, roles)
        data = await body(request, schemas.DiscoveryRun)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            last = repo.list_discovery_runs(cur, 1)
        if last and (dt.datetime.now(dt.timezone.utc) - last[0]["created_at"]).total_seconds() < DISCOVERY_PAUSE:
            raise ApiError(429, "too_many_requests", "wait a few seconds before searching the job boards again")
        # No transaction is open while the boards answer.
        found = await run_in_threadpool(discovery.discover, data.boards, data.titles, data.locations, fetch=fetch_json)
        new = known = skipped = 0
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            sources = {}
            for x in found["postings"]:
                if repo.find_posting_by_url(cur, x["url"]):
                    known += 1
                    continue
                if x["board"] not in sources:
                    sources[x["board"]] = repo.ensure_feed_source(
                        cur, f"{x['company']} (Greenhouse job board)", f"https://boards.greenhouse.io/{x['board']}")["id"]
                try:
                    _, created = services.ingest_posting(
                        cur, p.org_id, raw_text=x["text"], title=x["title"], company=x["company"], location=x["location"],
                        url=x["url"], source_id=sources[x["board"]], posted_at=x["posted_at"],
                        retrieved_at=x["retrieved_at"], actor_user_id=p.user_id)
                except services.ServiceError:  # no readable text: nothing to store
                    skipped += 1
                    continue
                new, known = new + created, known + (not created)
            summary = {"boards": len(data.boards), "matched": found["matched"], "new": new, "known": known, "skipped": skipped,
                       "board_failures": [{"board": b["board"], "listing_error": b["error"],
                                           "detail_failures": b["detail_failures"],
                                           "detail_error_types": b["detail_error_types"]}
                                          for b in found["boards"] if b["error"] or b["detail_failures"]]}
            audit.append(cur, p.org_id, "discovery.completed", actor_kind="user", actor_user_id=p.user_id, details=summary)
        return JSON({**summary, "fetched": len(found["postings"]), "limit": discovery.MAX_RESULTS, "boards": found["boards"]},
                    status_code=201)

    async def matches(request):
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            row, _ = own_profile(cur, p)
            rows = repo.list_open_postings_with_text(cur)
        items = [matching.match(row["data"], x) for x in rows]
        items.sort(key=lambda x: (x["score"] is None, -(x["score"] or 0)))
        return JSON({"items": items, "method": matching.METHOD, "llm_used": False,
                     "profile": {**{k: row[k] for k in ("id", "display_name", "is_synthetic")},
                                 **{k: matching.names(row["data"], k) for k in ("target_roles", "locations")}}})

    async def dashboard(request):
        p = reader(request, {"candidate", "organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            out = repo.pipeline_summary(cur, p.user_id)
            row = repo.get_own_profile(cur, p.user_id)
        data = row["data"] if row else {}
        wanted = ("headline", "summary", "years", "skills", "experience", "education", "target_roles", "locations",
                  "employment_types", "work_authorization", "deal_breakers")
        missing = [k for k in wanted if data.get(k) in (None, "", [], {})]
        return JSON({**out, "profile": {"exists": row is not None, "missing": missing,
                                        "complete_percent": round(100 * (len(wanted) - len(missing)) / len(wanted))}})

    async def agent_decisions(request):
        roles = {"candidate", "organization_admin"}
        if request.method == "POST":
            p = writer(request, roles)
            data = await body(request, schemas.AgentDecision)
            with db.tenant(p.org_id, p.tenant_grant) as cur:
                _, fields = own_profile(cur, p)
                entry = job_agent.Decisions().record_decision(data.job_id, data.decision, fields)
                if entry is None:
                    raise ApiError(409, "action_unavailable", "the agent proposes no such action for this job")
                event = audit.append(cur, p.org_id, f"agent.decision_{data.decision}", actor_kind="user",
                                     actor_user_id=p.user_id, target_type="agent_job",
                                     details={"job_ref": data.job_id, "score": entry["score"], "band": entry["band"],
                                              "simulated": True})
            return JSON({**AGENT_NOTICE, "job_id": data.job_id, "decision": data.decision,
                         "result": entry["result"], "audit_seq": event["seq"]}, status_code=201)
        p = reader(request, roles)
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            items = repo.list_agent_decisions(cur, p.user_id)
        for item in items:
            job = job_agent.job(item["job_id"]) or {}
            item.update(title=job.get("title"), company=job.get("company"))
        return JSON({**AGENT_NOTICE, "items": items})

    async def audit_events(request):
        p = reader(request, {"organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON({"items": repo.list_audit_events(cur, limit=query_int(request, "limit", 100, 1, 500),
                                                         after_seq=query_int(request, "after_seq", 0, 0, 10**12))})

    async def audit_verify(request):
        p = reader(request, {"organization_admin"})
        with db.tenant(p.org_id, p.tenant_grant) as cur:
            return JSON(audit.verify(cur, p.org_id))

    v1 = "/api/v1"
    routes = [
        Route(f"{v1}/health", health, methods=["GET"]),
        Route(f"{v1}/ready", ready, methods=["GET"]),
        Route(f"{v1}/me", me, methods=["GET"]),
        Route(f"{v1}/auth/organizations", auth_organizations, methods=["GET"]),
        Route(f"{v1}/platform/admin", platform_status, methods=["GET"]),
        Route(f"{v1}/platform/users/{{user_id}}/status", platform_account_status, methods=["POST"]),
        Route(f"{v1}/organizations/{{org_id}}/members/{{user_id}}/role", member_role, methods=["POST"]),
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
        Route(f"{v1}/capabilities", capabilities, methods=["GET"]),
        Route(f"{v1}/dashboard", dashboard, methods=["GET"]),
        Route(f"{v1}/discovery/runs", discovery_runs, methods=["GET", "POST"]),
        Route(f"{v1}/matches", matches, methods=["GET"]),
        Route(f"{v1}/agent/runs", agent_runs, methods=["POST"]),
        Route(f"{v1}/agent/decisions", agent_decisions, methods=["GET", "POST"]),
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

    async def on_tenant_required(request, exc: TenantRequired):
        return error_response(403, "forbidden", "tenant access could not be verified")

    async def on_unexpected(request, exc: Exception):
        import psycopg.errors  # noqa: PLC0415
        if isinstance(exc, psycopg.errors.UniqueViolation):
            return error_response(409, "conflict", "a record with these values already exists")
        if isinstance(exc, (psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation)):
            return error_response(422, "constraint_violation", "the request breaks a data constraint")
        # Log the type only: messages can quote request data.
        log.error("unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path)
        return error_response(500, "internal_error", "internal server error")

    routes[2:2] = [Route(f"{v1}/auth/register", register, methods=["POST"]),
                   Route(f"{v1}/auth/login", login, methods=["POST"]),
                   Route(f"{v1}/auth/logout", logout, methods=["POST"]),
                   Route(f"{v1}/auth/csrf", csrf, methods=["GET"]),
                   Route(f"{v1}/auth/activate", activate, methods=["POST"]),
                   Route(f"{v1}/auth/verify", verify_page, methods=["GET"]),
                   Route(f"{v1}/auth/oidc/start", oidc_start, methods=["GET"]),
                   Route(f"{v1}/auth/oidc/callback", oidc_callback, methods=["GET"])]
    application = Starlette(routes=routes, exception_handlers={
        ApiError: on_api_error, services.ServiceError: on_service_error, HTTPException: on_http_error,
        TenantRequired: on_tenant_required, Exception: on_unexpected})
    application.state.db = db
    # Vercel's Starlette app receives requests that are not promoted to CDN static
    # files. Keep the workspace under its own prefix; API routes remain unchanged.
    workspace_dir = Path.cwd() / "public" / "app"
    application.mount("/app", StaticFiles(directory=workspace_dir, html=True, check_dir=False), name="workspace")

    async def cookie_csrf_guard(request, call_next):
        if request.cookies.get("session") and request.method not in {"GET", "HEAD", "OPTIONS"}:
            try:
                require_csrf(request, web_origin)
            except AuthConfigError:
                return error_response(403, "csrf_failed", "request could not be verified")
            with db.auth() as cur:
                cur.execute("SELECT auth_session_csrf(%s,%s) AS valid",
                            (session_digest(request.cookies["session"]),
                             session_digest(request.cookies.get("csrf_token", ""))))
                valid = cur.fetchone()["valid"]
                login_retry = request.method == "POST" and request.url.path == "/api/v1/auth/login"
                if not valid and request.url.path != "/api/v1/auth/logout" and not login_retry:
                    return error_response(403, "csrf_failed", "request could not be verified")
        return await call_next(request)

    application.add_middleware(BaseHTTPMiddleware, dispatch=cookie_csrf_guard)
    if web_origin:
        # Outermost, so refusals also reach the website as readable errors.
        application.add_middleware(CORSMiddleware, allow_origins=[web_origin], allow_credentials=True,
                                   allow_methods=["GET", "POST", "PATCH", "DELETE"],
                                   allow_headers=["Content-Type", "X-CSRF-Token", "X-Organization-Id"])
    return application


def _from_environment() -> Starlette:  # pragma: no cover - process entry point
    from backend.db import migrate as _m  # noqa: F401,PLC0415
    from backend.app.db import Database  # noqa: PLC0415
    environment = backend_environment()
    production = environment == "production"
    url = os.environ.get("APP_DATABASE_URL") or (None if production else os.environ.get("DATABASE_URL"))
    auth_url = os.environ.get("AUTH_DATABASE_URL")
    authenticator = None
    if os.environ.get("BACKEND_DEV_AUTH") == "1":
        try:
            authenticator = DevHeaderAuthenticator()
        except AuthConfigError as exc:
            raise RuntimeError(str(exc)) from None
    elif os.environ.get("OIDC_ISSUER"):
        required = {"OIDC_ISSUER": os.environ.get("OIDC_ISSUER"),
                    "OIDC_CLIENT_ID": os.environ.get("OIDC_CLIENT_ID"),
                    "OIDC_CLIENT_SECRET": os.environ.get("OIDC_CLIENT_SECRET"),
                    "OIDC_REDIRECT_URI": os.environ.get("OIDC_REDIRECT_URI"),
                    "OIDC_AUTHORIZATION_ENDPOINT": os.environ.get("OIDC_AUTHORIZATION_ENDPOINT"),
                    "OIDC_TOKEN_ENDPOINT": os.environ.get("OIDC_TOKEN_ENDPOINT"),
                    "OIDC_JWKS_URI": os.environ.get("OIDC_JWKS_URI")}
        missing = [key for key, value in required.items() if not value]
        if missing:
            raise RuntimeError("incomplete OIDC configuration: " + ", ".join(missing))
        authenticator = OIDCAuthenticator(issuer=required["OIDC_ISSUER"], client_id=required["OIDC_CLIENT_ID"],
                    client_secret=required["OIDC_CLIENT_SECRET"], redirect_uri=required["OIDC_REDIRECT_URI"],
                    authorization_endpoint=required["OIDC_AUTHORIZATION_ENDPOINT"],
                    token_endpoint=required["OIDC_TOKEN_ENDPOINT"], jwks_uri=required["OIDC_JWKS_URI"],
                    metadata_url=os.environ.get("OIDC_METADATA_URL"))
    # Without OIDC_ISSUER (the deployment default) there is no external identity provider:
    # email/password sign-in with opaque, hashed browser sessions in every environment.
    if not url:
        raise RuntimeError("APP_DATABASE_URL is not set")
    if not auth_url:
        raise RuntimeError("AUTH_DATABASE_URL for the trusted authentication role is not set")
    try:
        mailer = mail.mailer_from_environment()
        public_url = public_base_url(os.environ.get("BACKEND_PUBLIC_URL"), environment)
    except (mail.MailConfigError, AuthConfigError) as exc:
        raise RuntimeError(str(exc)) from None
    if os.environ.get("BACKEND_PASSWORD_REGISTRATION") == "1" and not is_local(environment) \
            and (mailer is None or public_url is None):
        # Refuse to start rather than run with registration silently off or, worse, on
        # without a way to prove address ownership.
        raise RuntimeError("password registration outside development needs email delivery "
                           "(EMAIL_PROVIDER, RESEND_API_KEY, EMAIL_FROM) and BACKEND_PUBLIC_URL")
    if production:
        rate_secret = os.environ.get("BACKEND_RATE_LIMIT_SECRET", "")
        if len(rate_secret) < 32:
            raise RuntimeError("BACKEND_RATE_LIMIT_SECRET must contain at least 32 characters in production")
    if authenticator is None:
        authenticator = SessionAuthenticator()
    # Checks both the application and the authentication login (identity, attributes,
    # memberships, and the role settings of BACKEND_DB_PROFILE) before serving anything.
    return create_app(Database(url, auth_dsn=auth_url, verify_logins=True), authenticator=authenticator,
                      environment=environment, mailer=mailer, public_url=public_url or "")


def __getattr__(name):  # `uvicorn backend.api.app:app` builds the app on first access
    if name == "app":
        return _from_environment()
    raise AttributeError(name)
