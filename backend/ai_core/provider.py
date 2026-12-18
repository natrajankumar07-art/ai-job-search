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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from . import pricing

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0


class ProviderError(Exception):
    """The call did not produce a usable result.

    billed: True when the API billed the call, False when it did not (for
    example a rejected request or a connection failure), None when unknown.
    usage and cost_usd are set when the response reported them.
    """

    def __init__(self, message: str, *, billed: bool | None = None, usage: Usage | None = None,
                 cost_usd: float | None = None, model: str | None = None):
        super().__init__(message)
        self.billed = billed
        self.usage = usage
        self.cost_usd = cost_usd
        self.model = model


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


class Budget:
    """A spending limit in USD, checked before each call and charged after it,
    including after a call that failed but was billed."""

    def __init__(self, limit_usd: float):
        if limit_usd <= 0:
            raise ValueError("limit_usd must be positive")
        self.limit_usd = float(limit_usd)
        self.spent_usd = 0.0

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
        if self.spent_usd + estimate > self.limit_usd:
            raise BudgetExceeded(
                f"worst-case cost ${estimate:.4f} plus ${self.spent_usd:.4f} spent exceeds the "
                f"${self.limit_usd:.2f} budget", billed=False)

    def _add(self, cost: float | None, fallback_estimate: float | None) -> None:
        if cost is not None:
            self.spent_usd += cost
        elif fallback_estimate is not None:
            self.spent_usd += fallback_estimate
        else:
            # Nothing to go on: treat the budget as spent rather than charge nothing.
            self.spent_usd = max(self.spent_usd, self.limit_usd)

    def charge(self, result: ModelResult, request: ModelRequest | None = None) -> None:
        if result.recorded:
            return
        self._add(result.cost_usd, self.worst_case(request) if request else None)

    def charge_failure(self, error: ProviderError, request: ModelRequest,
                       models: tuple[str, ...] | None = None) -> None:
        """Charge a call that raised. Not billed: nothing. Billed with a known
        cost: that cost. Billed or unknown without a cost: the worst case."""
        if error.billed is False:
            return
        self._add(error.cost_usd, self.worst_case(request, models))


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
    never reads, stores or logs them."""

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
            client = anthropic.Anthropic()
        self.client = client
        self.use_fallbacks = use_fallbacks
        self._api_error = anthropic.APIError if anthropic is not None else None
        self._status_error = getattr(anthropic, "APIStatusError", None) if anthropic is not None else None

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
                raise ProviderError(f"API error: {type(exc).__name__}: {exc}", billed=billed) from exc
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
