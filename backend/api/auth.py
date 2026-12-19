"""Account credentials, opaque sessions, OIDC validation and API principals.

DevHeaderAuthenticator is local-only. Production uses session or OIDC authentication.
Every tenant request checks active membership in the database and then runs under
PostgreSQL RLS for that organization; client-provided organization ids are never trusted
without that membership check.
"""

from __future__ import annotations

import os
import hashlib
import hmac
import secrets
import time
import uuid
from urllib.parse import urlsplit
from dataclasses import dataclass
from typing import Protocol

from backend.app.environment import is_local

WRITE_ROLES = {"owner", "admin", "member"}
ADMIN_ROLES = {"owner", "admin"}


class Authenticator(Protocol):
    def user_id(self, request) -> uuid.UUID | None: ...


class AuthConfigError(Exception):
    pass


class DevHeaderAuthenticator:
    HEADER = "x-dev-user-id"

    def __init__(self, *, environ=None):
        env = os.environ if environ is None else environ
        if not is_local((env.get("BACKEND_ENV") or "").strip().lower()):
            raise AuthConfigError("development header authentication needs BACKEND_ENV=development or test "
                                  "and is refused in production")
        if env.get("BACKEND_DEV_AUTH") != "1":
            raise AuthConfigError("development header authentication needs BACKEND_DEV_AUTH=1")

    def user_id(self, request) -> uuid.UUID | None:
        raw = request.headers.get(self.HEADER)
        try:
            return uuid.UUID(raw) if raw else None
        except ValueError:
            return None


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    org_id: uuid.UUID
    role: str
    app_role: str = "candidate"
    is_platform_admin: bool = False
    tenant_grant: object = None  # a backend.app.db.SessionGrant

    @property
    def can_write(self) -> bool:
        return self.role in WRITE_ROLES and self.app_role in {"candidate", "recruiter", "organization_admin", "legacy"}

    @property
    def is_admin(self) -> bool:
        return (self.role in ADMIN_ROLES and self.app_role in {"organization_admin", "legacy"}) or self.is_platform_admin


class PostgresLoginLimiter:
    """Atomic shared limiter. Storage errors fail closed at the caller."""
    def __init__(self, db, limit=10, window=60):
        self.db, self.limit, self.window = db, limit, window

    def allow(self, keys):
        with self.db.auth() as cur:
            for key in keys:
                cur.execute("SELECT auth_rate_limit(%s,%s,%s) AS allowed", (key, self.limit, self.window))
                if not cur.fetchone()["allowed"]:
                    return False
        return True


def hash_password(password: str) -> str:
    from argon2 import PasswordHasher
    return PasswordHasher().hash(password)


def verify_password(encoded: str, password: str) -> bool:
    from argon2 import PasswordHasher, exceptions
    try:
        return PasswordHasher().verify(encoded, password)
    except (exceptions.VerificationError, exceptions.InvalidHashError):
        return False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def session_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def trusted_web_origin(value, environment):
    """The one other origin whose pages may call this API (the website), or None.

    Exact scheme://host[:port]; no wildcard, list or path. HTTPS outside development and test.
    """
    value = (value or "").strip().lower()
    if not value:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or "*" in value or "," in value
            or "@" in parsed.netloc or value != f"{parsed.scheme}://{parsed.netloc}"):
        raise AuthConfigError("BACKEND_WEB_ORIGIN must be one exact origin such as https://www.example.com")
    if parsed.scheme != "https" and not is_local(environment):
        raise AuthConfigError("BACKEND_WEB_ORIGIN must use https")
    return value


def require_csrf(request, web_origin=None):
    # Cookie-authenticated unsafe methods require an explicit CSRF token and an Origin that
    # is this host or the one configured website origin.
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    csrf = request.headers.get("x-csrf-token")
    cookie = request.cookies.get("csrf_token")
    parsed = urlsplit(origin or "")
    if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path or parsed.query or parsed.fragment
            or not host or (parsed.netloc.lower() != host.lower() and (origin or "").lower() != web_origin)
            or not csrf or not cookie
            or not hmac.compare_digest(csrf, cookie)):
        raise AuthConfigError("csrf")


class OIDCAuthenticator:
    """Authorization-code OIDC using Authlib JOSE and trusted issuer JWKS."""
    def __init__(self, *, issuer, client_id, client_secret, redirect_uri,
                 authorization_endpoint, token_endpoint, jwks_uri, metadata_url=None,
                 httpx_client=None, environ=None):
        env = os.environ if environ is None else environ
        if not all((issuer, client_id, client_secret, redirect_uri, authorization_endpoint, token_endpoint, jwks_uri)):
            raise AuthConfigError("OIDC configuration is required in production")
        # HTTPS is required everywhere except an explicit development or test environment.
        if not is_local((env.get("BACKEND_ENV") or "").strip().lower()):
            urls = (issuer, redirect_uri, authorization_endpoint, token_endpoint, jwks_uri,
                    metadata_url or issuer.rstrip("/") + "/.well-known/openid-configuration")
            if any(urlsplit(url).scheme != "https" or not urlsplit(url).hostname for url in urls):
                raise AuthConfigError("production OIDC endpoints and redirect URI must use HTTPS")
        self.issuer, self.client_id, self.client_secret = issuer, client_id, client_secret
        self.redirect_uri, self.authorization_endpoint = redirect_uri, authorization_endpoint
        self.token_endpoint, self.jwks_uri = token_endpoint, jwks_uri
        self.metadata_url = metadata_url or issuer.rstrip("/") + "/.well-known/openid-configuration"
        self.httpx_client = httpx_client

    def authorization_url(self, state, nonce, verifier):
        from authlib.oauth2.client import OAuth2Client
        oauth = OAuth2Client(None, client_id=self.client_id, redirect_uri=self.redirect_uri,
                             scope="openid email profile", code_challenge_method="S256")
        url, returned_state = oauth.create_authorization_url(
            self.authorization_endpoint, state=state, code_verifier=verifier,
            nonce=nonce, response_type="code")
        if returned_state != state:
            raise AuthConfigError("oidc_state_error")
        return url

    async def validate_callback(self, code, verifier):
        import httpx
        from joserfc import jwk, jwt
        client = self.httpx_client or httpx.AsyncClient(timeout=10.0, follow_redirects=False)
        owns_client = self.httpx_client is None
        try:
            metadata_resp = await client.get(self.metadata_url, headers={"Accept": "application/json"})
            metadata_resp.raise_for_status()
            metadata = metadata_resp.json()
            if (metadata.get("issuer") != self.issuer
                    or metadata.get("authorization_endpoint") != self.authorization_endpoint
                    or metadata.get("token_endpoint") != self.token_endpoint
                    or metadata.get("jwks_uri") != self.jwks_uri):
                raise AuthConfigError("oidc_metadata_invalid")
            token_resp = await client.post(self.token_endpoint, data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "client_id": self.client_id, "code_verifier": verifier,
            }, auth=(self.client_id, self.client_secret), headers={"Accept": "application/json"})
            token_resp.raise_for_status()
            id_token = token_resp.json().get("id_token")
            if not isinstance(id_token, str):
                raise AuthConfigError("oidc_token_invalid")
            jwks_resp = await client.get(self.jwks_uri, headers={"Accept": "application/json"})
            jwks_resp.raise_for_status()
            keyset = jwk.KeySet.import_key_set(jwks_resp.json())
            token = jwt.decode(id_token, keyset, algorithms=["RS256"])
            claims = token.claims
            now = int(time.time())
            aud = claims.get("aud")
            audiences = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
            nbf = claims.get("nbf")
            if (claims.get("iss") != self.issuer or self.client_id not in audiences
                    or ("azp" in claims and claims.get("azp") != self.client_id)
                    or (len(audiences) > 1 and claims.get("azp") != self.client_id)
                    or not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= now - 60
                    or not isinstance(claims.get("iat"), (int, float)) or claims["iat"] > now + 60
                    or (nbf is not None and (not isinstance(nbf, (int, float)) or nbf > now + 60))
                    or not isinstance(claims.get("sub"), str) or not claims["sub"]):
                raise AuthConfigError("oidc_token_invalid")
            return claims
        except AuthConfigError:
            raise
        except Exception:
            raise AuthConfigError("oidc_token_invalid") from None
        finally:
            if owns_client:
                await client.aclose()

    def user_id(self, request):
        # OIDC establishes a normal revocable browser session; subsequent API
        # authorization uses that session exactly like password authentication.
        return SessionAuthenticator().user_id(request)


class SessionAuthenticator:
    def user_id(self, request):
        raw = request.cookies.get("session")
        if not raw:
            return None
        request.state.auth_session_hash = session_digest(raw)
        with request.app.state.db.auth() as cur:
            cur.execute("SELECT auth_session_user(%s) AS user_id", (request.state.auth_session_hash,))
            row = cur.fetchone()
        return row["user_id"] if row else None
