"""Per-token prices for cost accounting.

Source: Anthropic first-party API list prices as published in the Claude API
reference bundled with Claude Code, cached 2026-11-03. Prices change: confirm
against https://platform.claude.com/docs/en/about-claude/pricing before using
these numbers for anything beyond development estimates.

A model that is not listed has no price here; its cost is reported as None,
never guessed.
"""

from __future__ import annotations

from dataclasses import dataclass

PRICES_AS_OF = "2026-11-03"

# Cache writes (5-minute TTL) are billed at 1.25x the input price.
CACHE_WRITE_MULTIPLIER = 1.25


@dataclass(frozen=True)
class Price:
    input: float  # USD per million input tokens
    output: float  # USD per million output tokens
    cache_read: float | None  # USD per million cache-read tokens; None when not published in the source


PRICES = {
    "claude-opus-5-5": Price(input=4.00, output=20.00, cache_read=0.20),
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_read=0.10),
    # Haiku 5.5 prices apply to prompts up to 100K tokens. Cache-read prices not
    # in the source are None, so a call with cache reads gets no cost (see cost_usd).
    "claude-haiku-5-5": Price(input=0.10, output=0.50, cache_read=None),
    # Server-side fallback targets (see FALLBACK_TARGETS).
    "claude-opus-5": Price(input=5.00, output=25.00, cache_read=None),
    "claude-opus-4-8": Price(input=5.00, output=25.00, cache_read=None),
    # Groq's Free plan: no charge, limited by quota. Only GroqFreeProvider uses this id, and it
    # starts only when the operator has confirmed the key's account is on that plan.
    "groq-free/openai/gpt-oss-120b": Price(input=0.0, output=0.0, cache_read=0.0),
}

# Models the API may rerun a declined request on with `fallbacks: "default"`.
# The source lists claude-opus-4-8 and claude-opus-5 as the supported targets;
# budgets assume the dearest of them.
FALLBACK_TARGETS = ("claude-opus-4-8", "claude-opus-5")


def cost_usd(model: str, *, input_tokens: int, output_tokens: int,
             cache_creation_tokens: int = 0, cache_read_tokens: int = 0) -> float | None:
    """Cost of one call in USD, or None when any part of it has no known price."""
    price = PRICES.get(model)
    if price is None:
        return None
    if cache_read_tokens and price.cache_read is None:
        return None
    total = (input_tokens * price.input
             + output_tokens * price.output
             + cache_creation_tokens * price.input * CACHE_WRITE_MULTIPLIER
             + (cache_read_tokens * price.cache_read if cache_read_tokens else 0.0))
    return round(total / 1_000_000, 6)


def worst_case_usd(model: str, *, prompt_chars: int, max_tokens: int) -> float | None:
    """Upper-bound estimate before a call, for budget checks.

    Counts one token per 2 characters of prompt (deliberately pessimistic;
    English averages nearer 4) and the full max_tokens of output.
    """
    price = PRICES.get(model)
    if price is None:
        return None
    return round(((prompt_chars / 2) * price.input + max_tokens * price.output) / 1_000_000, 6)
