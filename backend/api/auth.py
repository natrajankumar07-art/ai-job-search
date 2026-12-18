"""Who is calling, and for which organization.

No production identity provider is wired in yet (OIDC is planned: SAAS_ARCHITECTURE
D2). Until it is, create_app() has no authenticator and every tenant endpoint answers
401. DevHeaderAuthenticator exists for local development and tests only: it trusts an
X-Dev-User-Id header, so it is refused unless BACKEND_DEV_AUTH=1 and refused outright
when BACKEND_ENV=production.

Whatever authenticates the user, the organization is checked in the database on every
request (app_membership): a user who is not an active member of an active organization
gets 403, and the organization id is never taken on trust from the client alone.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Protocol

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
        if env.get("BACKEND_ENV", "development").lower() == "production":
            raise AuthConfigError("development header authentication is refused when BACKEND_ENV=production")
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

    @property
    def can_write(self) -> bool:
        return self.role in WRITE_ROLES

    @property
    def is_admin(self) -> bool:
        return self.role in ADMIN_ROLES
