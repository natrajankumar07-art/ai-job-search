"""Model-provider interface.

A task builds a ModelRequest; a provider turns it into a ModelResult whose
`data` is the parsed JSON that matched the request's schema. Two providers:

- AnthropicProvider calls the Claude API through the official `anthropic` SDK
  (imported only when constructed, so the rest of the package and its tests run
  without it installed).
- RecordedProvider replays a saved result, for tests and for re-grading an
  evaluation without paying for a new call. It refuses a recording made from
  a different request.

Every result carries the model that served it, token counts and the cost, so
callers can store them with the output (docs/SAAS_ARCHITECTURE.md section 7).
A call that fails after the API billed it raises a ProviderError that carries
the same usage and cost, so a Budget can still charge it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from . import pricing

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Sent with every request. gzip only: a response compressed with a codec the
# local Python cannot decode (an old brotli library) otherwise fails after the
# API has already billed the call, and the SDK reports it as a connection error.
REQUEST_HEADERS = {"Accept-Encoding": "gzip"}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0


class ProviderError(Exception):
    """The call did not produce a usable result.

    billed: True when the API billed the call, False when it did not (a
    request the API rejected with an error status, or one never sent), None
    when unknown (a connection failure or timeout: the request may have
    reached the API). usage and cost_usd are set when the response reported
    them. diagnostics holds redacted, CLI-safe details of an API failure (see
    api_error_diagnostics); it never holds credentials or request content.
    """

    def __init__(self, message: str, *, billed: bool | None = None, usage: Usage | None = None,
                 cost_usd: float | None = None, model: str | None = None, diagnostics: dict | None = None):
        super().__init__(message)
        self.billed = billed
        self.usage = usage
        self.cost_usd = cost_usd
        self.model = model
        self.diagnostics = diagnostics or {}


# Credential shapes removed from any text shown to the user: Anthropic keys and
# tokens, bearer values, and key=value / header-style secrets.
_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"(?i)\b(x-api-key|api[_-]?key|authorization|auth[_-]?token|access[_-]?token|refresh[_-]?token)"
               r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"),  # user:password@ in a URL (e.g. a proxy)
    re.compile(r"gsk_[A-Za-z0-9]+"),
)
_MAX_DETAIL = 300


def redact(text: object) -> str:
    """Strip credential-shaped substrings and cap the length."""
    out = str(text)
    out = _SECRET_PATTERNS[0].sub("sk-ant-[REDACTED]", out)
    out = _SECRET_PATTERNS[1].sub("Bearer [REDACTED]", out)
    out = _SECRET_PATTERNS[2].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
    out = _SECRET_PATTERNS[3].sub(r"\1[REDACTED]@", out)
    out = _SECRET_PATTERNS[4].sub("gsk_[REDACTED]", out)
    return out if len(out) <= _MAX_DETAIL else out[:_MAX_DETAIL] + "..."


def _cause_chain(exc: BaseException, limit: int = 6) -> list[BaseException]:
    chain, seen, current = [], set(), exc.__cause__ or exc.__context__
    while current is not None and id(current) not in seen and len(chain) < limit:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _retries_taken(exc: BaseException) -> int | None:
    for holder in (getattr(getattr(exc, "response", None), "request", None), getattr(exc, "request", None)):
        extensions = getattr(holder, "extensions", None)
        if isinstance(extensions, dict) and isinstance(extensions.get("retries_taken"), int):
            return extensions["retries_taken"]
    return None


def api_error_diagnostics(exc: BaseException, *, timeout_cls=None, connection_cls=None, status_cls=None,
                          max_retries: int | None = None) -> dict:
    """CLI-safe facts about an SDK failure: what kind it was, the SDK type, the
    underlying cause chain (type names, plus the OS error code and text for
    socket and TLS errors), retries, and for an HTTP status error the status,
    request id and API error type. Never the request, its headers or body."""
    if timeout_cls is not None and isinstance(exc, timeout_cls):
        kind = "timeout"
    elif connection_cls is not None and isinstance(exc, connection_cls):
        kind = "connection"
    elif status_cls is not None and isinstance(exc, status_cls):
        kind = "http_status"
    else:
        kind = "other"
    diag: dict = {"kind": kind, "error_type": type(exc).__name__,
                  "message": redact(getattr(exc, "message", None) or exc)}
    causes = _cause_chain(exc)
    if causes:
        diag["cause_chain"] = [type(c).__name__ for c in causes]
        for c in causes:  # only OS-level errors carry text that is safe and useful to show
            if isinstance(c, OSError) and (c.errno is not None or c.strerror):
                diag["os_error"] = redact(f"errno {c.errno}: {c.strerror}" if c.strerror else f"errno {c.errno}")
                break
    retries = _retries_taken(exc)
    if retries is not None:
        diag["retries_taken"] = retries
    if max_retries is not None:
        diag["max_retries"] = max_retries
    if kind == "http_status":
        diag["status_code"] = getattr(exc, "status_code", None)
        for attr, key in (("request_id", "request_id"), ("type", "api_error_type")):
            if getattr(exc, attr, None):
                diag[key] = redact(getattr(exc, attr))
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if headers is not None and headers.get("retry-after"):
            diag["retry_after"] = redact(headers.get("retry-after"))
    return diag


def describe_diagnostics(diag: dict) -> str:
    """One line for a CLI: kind, type, cause and retries."""
    if not diag:
        return ""
    parts = [f"{diag.get('kind')}: {diag.get('error_type')}"]
    if diag.get("status_code") is not None:
        parts.append(f"HTTP {diag['status_code']}" + (f" {diag['api_error_type']}" if diag.get("api_error_type") else ""))
    if diag.get("cause_chain"):
        parts.append("cause " + " <- ".join(diag["cause_chain"]))
    if diag.get("os_error"):
        parts.append(diag["os_error"])
    if "retries_taken" in diag:
        parts.append(f"retries {diag['retries_taken']}" + (f"/{diag['max_retries']}" if "max_retries" in diag else ""))
    if diag.get("request_id"):
        parts.append(f"request id {diag['request_id']}")
    if diag.get("retry_after"):
        parts.append(f"retry after {diag['retry_after']}s")
    return "; ".join(parts)


class ModelRefused(ProviderError):
    """The model (and any fallback) declined the request: stop_reason "refusal"."""


class ModelTruncated(ProviderError):
    """Output hit max_tokens before the JSON was complete."""


class BudgetExceeded(ProviderError):
    """The call would exceed the budget it was given."""


@dataclass(frozen=True)
class ModelRequest:
    task: str  # e.g. "evaluate_fit"
    prompt_version: str  # e.g. "evaluate_fit/1"
    system: str  # stable instructions, cached
    user: str  # per-call content
    schema: dict  # JSON schema the output must match
    model: str = DEFAULT_MODEL
    max_tokens: int = 16000
    effort: str = "high"


def request_fingerprint(request: ModelRequest) -> str:
    """SHA-256 of everything that shapes the answer: model, settings, prompt, input, schema."""
    doc = {"model": request.model, "max_tokens": request.max_tokens, "effort": request.effort,
           "prompt_version": request.prompt_version, "system": request.system, "user": request.user,
           "schema": request.schema}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass
class ModelResult:
    data: dict
    requested_model: str
    served_by: str  # the model that produced the answer (differs after a fallback)
    prompt_version: str
    usage: Usage = field(default_factory=Usage)
    cost_usd: float | None = None
    fallback_used: bool = False
    request_id: str | None = None
    request_sha256: str | None = None  # request_fingerprint() of the request that produced it
    recorded: bool = False  # True when replayed, not freshly generated

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, doc: dict) -> "ModelResult":
        doc = dict(doc)
        doc["usage"] = Usage(**doc.get("usage") or {})
        return cls(**doc)


class ModelProvider(Protocol):
    def complete(self, request: ModelRequest) -> ModelResult: ...


def possible_models(provider, request: ModelRequest) -> tuple[str, ...]:
    """Every model that could bill for this request, for the budget's worst case."""
    hook = getattr(provider, "possible_models", None)
    return tuple(hook(request)) if hook else (request.model,)


@dataclass
class Reservation:
    """Money held against the budget for a call whose cost is not confirmed."""
    id: int
    amount_usd: float
    reason: str
    reconciled_usd: float | None = None  # set by Budget.reconcile

    @property
    def open(self) -> bool:
        return self.reconciled_usd is None


class Budget:
    """A spending limit in USD, checked before each call and charged after it.

    Three figures are kept apart:
    - confirmed_usd: cost the API reported for calls it billed;
    - reserved_usd: worst-case holds for calls whose billing is unknown (a
      connection failure or timeout, or a billed call with no known cost);
    - remaining_usd: the limit minus both. A call is refused when its worst
      case exceeds remaining_usd, so an unknown outcome still blocks spending.

    A reservation is released only by reconcile(), with the amount the user
    confirmed from the Anthropic Console; nothing releases one silently.
    spent_usd is kept as an alias of confirmed_usd for older callers.
    """

    def __init__(self, limit_usd: float):
        if limit_usd <= 0:
            raise ValueError("limit_usd must be positive")
        self.limit_usd = float(limit_usd)
        self.confirmed_usd = 0.0
        self.reservations: list[Reservation] = []
        self.calls_authorised = 0  # calls that passed check(): with retries off, API requests started

    @property
    def spent_usd(self) -> float:
        return self.confirmed_usd

    @property
    def reserved_usd(self) -> float:
        return round(sum(r.amount_usd for r in self.reservations if r.open), 6)

    @property
    def committed_usd(self) -> float:
        return round(self.confirmed_usd + self.reserved_usd, 6)

    @property
    def remaining_usd(self) -> float:
        return round(max(self.limit_usd - self.committed_usd, 0.0), 6)

    def reserve(self, amount_usd: float, reason: str) -> Reservation:
        reservation = Reservation(id=len(self.reservations) + 1, amount_usd=round(float(amount_usd), 6),
                                  reason=redact(reason))
        self.reservations.append(reservation)
        return reservation

    def reconcile(self, reservation_id: int, actual_usd: float) -> None:
        """Replace a hold with the confirmed cost (0 when the Console shows the
        call was not billed). Explicit only: a reservation is never dropped
        by any other path."""
        if actual_usd < 0:
            raise ValueError("actual_usd cannot be negative")
        reservation = next((r for r in self.reservations if r.id == reservation_id), None)
        if reservation is None:
            raise KeyError(f"no reservation {reservation_id}")
        if not reservation.open:
            raise ValueError(f"reservation {reservation_id} is already reconciled")
        reservation.reconciled_usd = float(actual_usd)
        self.confirmed_usd += float(actual_usd)

    def summary(self) -> dict:
        return {"limit_usd": self.limit_usd, "calls_authorised": self.calls_authorised,
                "confirmed_usd": round(self.confirmed_usd, 6),
                "reserved_usd": self.reserved_usd, "remaining_usd": self.remaining_usd,
                "open_reservations": [{"id": r.id, "amount_usd": r.amount_usd, "reason": r.reason}
                                      for r in self.reservations if r.open]}

    @staticmethod
    def worst_case(request: ModelRequest, models: tuple[str, ...] | None = None) -> float | None:
        """Worst case across the requested model and any fallback: a decline after
        output has started bills the declined attempt and the fallback both."""
        chars = len(request.system) + len(request.user) + len(json.dumps(request.schema))
        estimates = [pricing.worst_case_usd(m, prompt_chars=chars, max_tokens=request.max_tokens)
                     for m in (models or (request.model,))]
        if any(e is None for e in estimates):
            return None
        first, rest = estimates[0], estimates[1:]
        return round(first + (max(rest) if rest else 0.0), 6)

    def check(self, request: ModelRequest, models: tuple[str, ...] | None = None) -> None:
        estimate = self.worst_case(request, models)
        if estimate is None:
            raise BudgetExceeded(
                f"no price for one of {', '.join(models or (request.model,))}; refusing to spend against an "
                "unknown cost", billed=False)
        if self.committed_usd + estimate > self.limit_usd:
            held = f" and ${self.reserved_usd:.4f} reserved for calls of unknown cost" if self.reserved_usd else ""
            raise BudgetExceeded(
                f"worst-case cost ${estimate:.4f} plus ${self.confirmed_usd:.4f} confirmed{held} exceeds the "
                f"${self.limit_usd:.2f} budget", billed=False)
        self.calls_authorised += 1

    def _add(self, cost: float | None, fallback_estimate: float | None, reason: str) -> None:
        if cost is not None:
            self.confirmed_usd += cost
        elif fallback_estimate is not None:
            self.reserve(fallback_estimate, reason)
        else:
            # Nothing to go on: hold everything still available rather than nothing.
            self.reserve(max(self.limit_usd - self.committed_usd, 0.0), reason + " (no estimate: rest of budget held)")

    def charge(self, result: ModelResult, request: ModelRequest | None = None) -> None:
        if result.recorded:
            return
        self._add(result.cost_usd, self.worst_case(request) if request else None,
                  f"billed call with no known cost (model {result.served_by})")

    def charge_failure(self, error: ProviderError, request: ModelRequest,
                       models: tuple[str, ...] | None = None) -> None:
        """Charge a call that raised. Not billed: nothing. Billed with a known
        cost: confirmed at that cost. Billing unknown, or billed with no known
        cost: the worst case is reserved, not counted as spent."""
        if error.billed is False:
            return
        if error.billed and error.cost_usd is not None:
            self._add(error.cost_usd, None, "")
            return
        kind = error.diagnostics.get("kind") or type(error).__name__
        state = "billed, cost unknown" if error.billed else "billing unknown"
        # Retries are off, so this is one request. If the SDK reports it made
        # more anyway, hold the worst case for each of them.
        retries = error.diagnostics.get("retries_taken")
        attempts = retries + 1 if isinstance(retries, int) and retries > 0 else 1
        estimate = self.worst_case(request, models)
        if estimate is not None and attempts > 1:
            estimate = round(estimate * attempts, 6)
            state += f", {attempts} requests"
        self._add(None, estimate, f"{kind} failure, {state}")


def parse_json_text(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"model output is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ProviderError("model output is not a JSON object")
    return data


def answer_text(content) -> str | None:
    """The answer's text: the first text block after the last fallback block.

    When a model is declined after it started answering, its partial text comes
    before the `fallback` block that marks the switch, and the fallback model's
    answer follows it.
    """
    blocks = list(content or [])
    start = 0
    for i, block in enumerate(blocks):
        if getattr(block, "type", None) == "fallback":
            start = i + 1
    return next((b.text for b in blocks[start:] if getattr(b, "type", None) == "text"), None)


class AnthropicProvider:
    """Calls the Claude API. Credentials come from the environment (the SDK's own
    resolution: ANTHROPIC_API_KEY, or an `ant auth login` profile); this class
    never reads, stores or logs them.

    One complete() is one HTTP request: the SDK's automatic retries are turned
    off, because a retried request is billed again and a Budget checks each
    call once. A client whose retries cannot be turned off is refused.
    """

    def __init__(self, *, client=None, use_fallbacks: bool = True):
        try:
            import anthropic  # noqa: PLC0415 - optional dependency
        except ImportError:
            anthropic = None
        if client is None:
            if anthropic is None:
                raise ProviderError(
                    "the anthropic package is not installed: python3 -m pip install -r backend/requirements.txt",
                    billed=False)
            client = anthropic.Anthropic(max_retries=0)
        elif hasattr(client, "with_options"):
            client = client.with_options(max_retries=0)
        retries = getattr(client, "max_retries", 0)
        if retries != 0:
            raise ProviderError(
                f"the API client retries failed requests (max_retries={retries!r}) and cannot be set to 0; "
                "each retry is billed separately, so budgeted calls refuse it", billed=False)
        self.client = client
        self.use_fallbacks = use_fallbacks
        self._api_error = anthropic.APIError if anthropic is not None else None
        self._status_error = getattr(anthropic, "APIStatusError", None) if anthropic is not None else None
        self._connection_error = getattr(anthropic, "APIConnectionError", None) if anthropic is not None else None
        self._timeout_error = getattr(anthropic, "APITimeoutError", None) if anthropic is not None else None

    def possible_models(self, request: ModelRequest) -> tuple[str, ...]:
        if not self.use_fallbacks:
            return (request.model,)
        targets = tuple(m for m in pricing.FALLBACK_TARGETS if m != request.model)
        dearest = max(targets, key=lambda m: pricing.worst_case_usd(m, prompt_chars=0, max_tokens=1) or float("inf"))
        return (request.model, dearest)

    def _params(self, request: ModelRequest) -> dict:
        params = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            # Stable instructions first, marked for caching. The per-call content
            # (profile and posting) comes after, so it never breaks the prefix.
            "system": [{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": request.user}],
            "output_config": {
                "effort": request.effort,
                "format": {"type": "json_schema", "schema": request.schema},
            },
        }
        if self.use_fallbacks:
            # On a safety decline the API reruns the request on Anthropic's
            # recommended fallback model instead of returning a refusal.
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        params["extra_headers"] = dict(REQUEST_HEADERS)
        return params

    def complete(self, request: ModelRequest) -> ModelResult:
        params = self._params(request)
        messages = self.client.beta.messages if self.use_fallbacks else self.client.messages
        try:
            response = messages.create(**params)
        except Exception as exc:
            if self._api_error is not None and isinstance(exc, self._api_error):
                # The API does not bill a request it rejected with an error status
                # (4xx/5xx); a connection or timeout failure may or may not have run.
                billed = False if self._status_error and isinstance(exc, self._status_error) else None
                max_retries = getattr(self.client, "max_retries", None)
                diag = api_error_diagnostics(
                    exc, timeout_cls=self._timeout_error, connection_cls=self._connection_error,
                    status_cls=self._status_error, max_retries=max_retries if isinstance(max_retries, int) else None)
                raise ProviderError(f"API call failed ({describe_diagnostics(diag)}): {diag['message']}",
                                    billed=billed, diagnostics=diag) from exc
            raise

        u = response.usage
        usage = Usage(
            input_tokens=getattr(u, "input_tokens", 0) or 0,
            output_tokens=getattr(u, "output_tokens", 0) or 0,
            cache_creation_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
        )
        iterations = getattr(u, "iterations", None) or []
        fallback_used = any(getattr(i, "type", None) == "fallback_message" for i in iterations)
        served_by = getattr(response, "model", None) or request.model
        # After a fallback the totals mix two models' prices; cost is then
        # computed at the serving model's price and flagged by fallback_used.
        cost = pricing.cost_usd(served_by, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                                cache_creation_tokens=usage.cache_creation_tokens,
                                cache_read_tokens=usage.cache_read_tokens)
        billed = {"billed": True, "usage": usage, "cost_usd": cost, "model": served_by}

        # Check why it stopped before reading content: a refusal has no answer.
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise ModelRefused(f"request declined (category: {category or 'unspecified'})", **billed)
        if response.stop_reason == "max_tokens":
            raise ModelTruncated(f"output reached max_tokens={request.max_tokens}", **billed)

        text = answer_text(response.content)
        if text is None:
            raise ProviderError(f"no text block in the response (stop_reason {response.stop_reason})", **billed)
        try:
            data = parse_json_text(text)
        except ProviderError as exc:
            raise ProviderError(str(exc), **billed) from None
        return ModelResult(
            data=data,
            requested_model=request.model,
            served_by=served_by,
            prompt_version=request.prompt_version,
            usage=usage,
            cost_usd=cost,
            fallback_used=fallback_used,
            request_id=getattr(response, "_request_id", None),
            request_sha256=request_fingerprint(request),
        )


class GroqFreeProvider:
    """Calls an open-weight model on Groq's Free plan, through its OpenAI-compatible API.

    One complete() is one HTTP request: no retries, no redirects (the key must not travel)
    and no other model to fall back to. Groq's API does not say which plan a key is on, so
    the operator confirms it with GROQ_FREE_PLAN=1; a paid account would be billed.
    """

    URL = "https://api.groq.com/openai/v1/chat/completions"
    PREFIX = "groq-free/"
    model = "groq-free/openai/gpt-oss-120b"
    effort = "low"  # reasoning counts against the same small per-minute token quota
    TOKENS_PER_MINUTE = 8000  # prompt and completion together
    MIN_ANSWER_TOKENS = 2500

    def __init__(self, *, environ=os.environ, post=None):
        self._key = environ.get("GROQ_API_KEY", "").strip()
        if not self._key:
            raise ProviderError("GROQ_API_KEY is not set", billed=False)
        if environ.get("GROQ_FREE_PLAN") != "1":
            raise ProviderError("set GROQ_FREE_PLAN=1 to confirm the key's account is on Groq's Free plan "
                                "with no payment method", billed=False)
        if post is None:
            import httpx  # noqa: PLC0415
            post = httpx.post
        self._post = post

    def _fail(self, kind: str, message: str, *, billed=False, cls=ProviderError, **extra):
        message = redact(message)
        raise cls(message, billed=billed, diagnostics={"kind": kind, "message": message, **extra})

    def complete(self, request: ModelRequest) -> ModelResult:
        if not request.model.startswith(self.PREFIX):
            self._fail("unsupported_model", f"{request.model} is not a Groq Free plan model")
        prompt_tokens = (len(request.system) + len(request.user) + len(json.dumps(request.schema))) // 4
        room = self.TOKENS_PER_MINUTE - prompt_tokens - 200
        if room < self.MIN_ANSWER_TOKENS:
            self._fail("too_long", "the profile and posting are too long for Groq's Free plan token limit")
        body = {"model": request.model.removeprefix(self.PREFIX),
                "messages": [{"role": "system", "content": request.system},
                             {"role": "user", "content": request.user}],
                "max_completion_tokens": min(request.max_tokens, room),
                "reasoning_effort": request.effort,
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": request.task, "strict": True, "schema": request.schema}}}
        try:
            r = self._post(self.URL, json=body, timeout=120, follow_redirects=False,
                           headers={"authorization": f"Bearer {self._key}", "user-agent": "ai-job-search"})
        except Exception as exc:  # no answer: the request may or may not have run
            self._fail("connection", f"Groq could not be reached ({type(exc).__name__})", billed=None)
        if r.status_code == 429:
            wait = r.headers.get("retry-after", "")
            self._fail("rate_limit", "Groq's Free plan limit is reached"
                       + (f"; try again in {wait} seconds" if wait.isdigit() else ""), status=429)
        if r.status_code != 200:
            kind = {401: "authentication", 403: "permission", 404: "model_unavailable"}.get(r.status_code, "status")
            self._fail(kind, f"Groq refused the request (HTTP {r.status_code})", status=r.status_code)
        try:
            doc = r.json()
            choice, used = doc["choices"][0], doc.get("usage") or {}
            message, stop = choice["message"], choice.get("finish_reason")
            usage = Usage(input_tokens=int(used.get("prompt_tokens") or 0),
                          output_tokens=int(used.get("completion_tokens") or 0))
            served_by = self.PREFIX + str(doc.get("model") or body["model"])
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            self._fail("bad_response", "Groq's response could not be read")
        if message.get("refusal"):
            self._fail("refusal", "the model declined the request", cls=ModelRefused)
        if stop == "length":
            self._fail("truncated", "the answer did not fit in Groq's Free plan token limit", cls=ModelTruncated)
        return ModelResult(data=parse_json_text(message.get("content") or ""), requested_model=request.model,
                           served_by=served_by, prompt_version=request.prompt_version, usage=usage, cost_usd=0.0,
                           request_id=doc.get("id"), request_sha256=request_fingerprint(request))


class RecordedProvider:
    """Replays a saved ModelResult. Refuses a recording made from a different
    request (prompt, input, schema, model or settings), so a stale recording
    cannot pass for the current case."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def complete(self, request: ModelRequest) -> ModelResult:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            result = ModelResult.from_dict(doc["result"])
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ProviderError(f"cannot read recording {self.path}: {exc}", billed=False) from None
        if result.prompt_version != request.prompt_version:
            raise ProviderError(
                f"recording {self.path.name} is for {result.prompt_version}, not {request.prompt_version}; "
                "record it again with --live --record", billed=False)
        if result.request_sha256 != request_fingerprint(request):
            raise ProviderError(
                f"recording {self.path.name} was made from a different request (profile, posting, prompt, "
                "schema, model or settings changed); record it again with --live --record", billed=False)
        if not isinstance(result.data, dict):
            raise ProviderError(f"recording {self.path.name} holds no JSON object", billed=False)
        result.recorded = True
        return result


def save_recording(path: Path, result: ModelResult, *, note: str) -> None:
    if not result.request_sha256:
        raise ValueError("result has no request fingerprint; only live results can be recorded")
    doc = {"note": note, "result": {**result.to_dict(), "recorded": False}}
    Path(path).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
