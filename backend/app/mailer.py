"""Transactional email for account verification.

One provider is supported: Resend (https://resend.com), over its HTTPS API. Configuration
comes from the environment and is all-or-nothing:

    EMAIL_PROVIDER=resend
    RESEND_API_KEY=...            a sending-only key, kept in the host's secret store
    EMAIL_FROM=Name <no-reply@your-verified-domain>

Unset, there is no mailer and password registration stays disabled outside development
and test. Partly set, startup refuses (MailConfigError) rather than run half-configured.
Nothing here logs or returns the key, a recipient address or a provider response body.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from html import escape

log = logging.getLogger("backend.mailer")

PROVIDERS = ("resend",)
_SENDER = re.compile(r"^(?:[^<>@\r\n]{1,100} )?<?[^<>@\s]+@[^<>@\s]+\.[^<>@\s]+>?$")


class MailConfigError(RuntimeError):
    pass


class MailError(RuntimeError):
    """The provider did not accept a message. Carries no recipient or provider text."""


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    text: str
    html: str


class ResendMailer:
    ENDPOINT = "https://api.resend.com/emails"

    def __init__(self, api_key: str, sender: str, *, post=None, timeout: float = 10.0):
        if not api_key or not sender:
            raise MailConfigError("RESEND_API_KEY and EMAIL_FROM are required")
        if not _SENDER.match(sender):
            raise MailConfigError("EMAIL_FROM must be an address such as 'AI Job Search <no-reply@example.com>'")
        self._key, self.sender, self._timeout = api_key, sender, timeout
        self._post = post  # tests inject a fake; production uses httpx

    def send(self, message: Message) -> None:
        payload = {"from": self.sender, "to": [message.to], "subject": message.subject,
                   "text": message.text, "html": message.html}
        headers = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}
        try:
            if self._post is not None:
                status = self._post(self.ENDPOINT, payload, headers)
            else:
                import httpx  # noqa: PLC0415
                with httpx.Client(timeout=self._timeout, follow_redirects=False) as client:
                    status = client.post(self.ENDPOINT, json=payload, headers=headers).status_code
        except Exception as exc:
            log.error("email delivery failed: %s", type(exc).__name__)
            raise MailError("email delivery failed") from None
        if not 200 <= int(status) < 300:
            log.error("email provider refused a message: HTTP %s", status)
            raise MailError("email delivery failed")


def mailer_from_environment(environ=None) -> ResendMailer | None:
    env = os.environ if environ is None else environ
    names = ("EMAIL_PROVIDER", "RESEND_API_KEY", "EMAIL_FROM")
    present = {n: (env.get(n) or "").strip() for n in names}
    if not any(present.values()):
        return None
    missing = [n for n, v in present.items() if not v]
    if missing:
        raise MailConfigError("incomplete email configuration: " + ", ".join(missing))
    if present["EMAIL_PROVIDER"].lower() not in PROVIDERS:
        raise MailConfigError("EMAIL_PROVIDER must be one of: " + ", ".join(PROVIDERS))
    return ResendMailer(present["RESEND_API_KEY"], present["EMAIL_FROM"])


# --- messages ---------------------------------------------------------------------------

PRODUCT = "AI Job Search OS"


def verification_message(to: str, name: str | None, link: str) -> Message:
    hello = f"Hello {name}," if name else "Hello,"
    text = (f"{hello}\n\nConfirm your email address to activate your {PRODUCT} account:\n\n{link}\n\n"
            "The link works once and expires in 24 hours. If you did not create an account, ignore this "
            "email: nothing is activated without this step.\n")
    html = (f"<p>{escape(hello)}</p><p>Confirm your email address to activate your {PRODUCT} account:</p>"
            f'<p><a href="{escape(link, quote=True)}">Confirm my email address</a></p>'
            "<p>The link works once and expires in 24 hours. If you did not create an account, ignore this "
            "email: nothing is activated without this step.</p>")
    return Message(to, f"Confirm your email for {PRODUCT}", text, html)


def already_registered_message(to: str) -> Message:
    text = (f"Hello,\n\nSomeone tried to create a {PRODUCT} account with this email address, which already "
            "has an active account. Nothing was changed. Sign in with your existing password.\n\n"
            "If this was not you, you can ignore this email.\n")
    html = (f"<p>Hello,</p><p>Someone tried to create a {PRODUCT} account with this email address, which "
            "already has an active account. Nothing was changed. Sign in with your existing password.</p>"
            "<p>If this was not you, you can ignore this email.</p>")
    return Message(to, f"Your {PRODUCT} account", text, html)
