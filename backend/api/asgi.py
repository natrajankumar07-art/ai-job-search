"""ASGI entry point for hosted deployments (Vercel's Python runtime).

Vercel loads a top-level `app` variable from the module named by `tool.vercel.entrypoint`
in pyproject.toml. backend/api/app.py builds its app lazily through a module __getattr__,
which a platform that looks for a top-level name may not see, so this module builds it
explicitly at import time.

Construction runs every production check in backend.api.app._from_environment: an
explicit BACKEND_ENV, OIDC in production (development header authentication refused),
no password registration in production, a rate-limit secret of at least 32 characters,
APP_DATABASE_URL and AUTH_DATABASE_URL, and a startup verification of both runtime
database logins. Any failure stops the function from starting: nothing is served with a
partial or weakened configuration.
"""

from __future__ import annotations

from backend.api.app import _from_environment

app = _from_environment()
