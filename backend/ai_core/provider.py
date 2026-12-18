"""Model-provider interface.

A task builds a ModelRequest; a provider turns it into a ModelResult whose
`data` is the parsed JSON that matched the request's schema. Two providers:

- AnthropicProvider calls the Claude API through the official `anthropic` SDK
  (imported only when constructed, so the rest of the package and its tests run
  without it installed).
- RecordedProvider replays a saved result, for tests and for re-grading an
  evaluation without paying for a new call.

Every result carries the model that served it, token counts and the cost, so
callers can store them with the output (docs/SAAS_ARCHITECTURE.md section 7).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from . import pricing

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ProviderError(Exception):
    """The call did not produce a usable result."""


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


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0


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


class Budget:
    """A spending limit in USD, checked before each call and charged after it."""

    def __init__(self, limit_usd: float):
        if limit_usd <= 0:
            raise ValueError("limit_usd must be positive")
        self.limit_usd = float(limit_usd)
        self.spent_usd = 0.0

    def check(self, request: ModelRequest) -> None:
        estimate = pricing.worst_case_usd(request.model, prompt_chars=len(request.system) + len(request.user),
                                          max_tokens=request.max_tokens)
        if estimate is None:
            raise BudgetExceeded(f"no price for {request.model}; refusing to spend against an unknown cost")
        if self.spent_usd + estimate > self.limit_usd:
            raise BudgetExceeded(
                f"worst-case cost ${estimate:.4f} plus ${self.spent_usd:.4f} spent exceeds the "
                f"${self.limit_usd:.2f} budget")

    def charge(self, result: ModelResult) -> None:
        if result.recorded:
            return
        if result.cost_usd is None:
            # Unknown price: charge the worst case rather than nothing.
            self.spent_usd = self.limit_usd
        else:
            self.spent_usd += result.cost_usd


def parse_json_text(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"model output is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ProviderError("model output is not a JSON object")
    return data


class AnthropicProvider:
    """Calls the Claude API. Credentials come from the environment (the SDK's own
    resolution: ANTHROPIC_API_KEY, or an `ant auth login` profile); this class
    never reads, stores or logs them."""

    def __init__(self, *, client=None, use_fallbacks: bool = True):
        if client is None:
            try:
                import anthropic  # noqa: PLC0415 - optional dependency
            except ImportError:
                raise ProviderError(
                    "the anthropic package is not installed: python3 -m pip install -r backend/requirements.txt"
                ) from None
            client = anthropic.Anthropic()
        self.client = client
        self.use_fallbacks = use_fallbacks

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
        response = messages.create(**params)

        # Check why it stopped before reading content: a refusal has no answer.
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise ModelRefused(f"request declined (category: {category or 'unspecified'})")
        if response.stop_reason == "max_tokens":
            raise ModelTruncated(f"output reached max_tokens={request.max_tokens}")

        text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
        if text is None:
            raise ProviderError(f"no text block in the response (stop_reason {response.stop_reason})")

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
        return ModelResult(
            data=parse_json_text(text),
            requested_model=request.model,
            served_by=served_by,
            prompt_version=request.prompt_version,
            usage=usage,
            cost_usd=cost,
            fallback_used=fallback_used,
            request_id=getattr(response, "_request_id", None),
        )


class RecordedProvider:
    """Replays a saved ModelResult. Refuses a recording made with a different
    prompt version, so a stale recording cannot pass for the current prompt."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def complete(self, request: ModelRequest) -> ModelResult:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProviderError(f"cannot read recording {self.path}: {exc}") from None
        result = ModelResult.from_dict(doc["result"])
        if result.prompt_version != request.prompt_version:
            raise ProviderError(
                f"recording {self.path.name} is for {result.prompt_version}, not {request.prompt_version}; "
                "record it again with --live --record")
        result.recorded = True
        return result


def save_recording(path: Path, result: ModelResult, *, note: str) -> None:
    doc = {"note": note, "result": {**result.to_dict(), "recorded": False}}
    Path(path).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
