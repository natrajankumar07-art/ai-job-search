"""The deployment environment. There is no default: a missing or unknown BACKEND_ENV
refuses to start rather than silently running with development behaviour."""

from __future__ import annotations

import os

ENVIRONMENTS = ("production", "development", "test")


class EnvironmentNotSet(RuntimeError):
    pass


def backend_environment(environ=None) -> str:
    env = os.environ if environ is None else environ
    value = (env.get("BACKEND_ENV") or "").strip().lower()
    if value not in ENVIRONMENTS:
        raise EnvironmentNotSet("BACKEND_ENV must be set explicitly to production, development or test")
    return value


def is_local(environment: str) -> bool:
    """Development and test only; never true for a missing or unknown value."""
    return environment in ("development", "test")
