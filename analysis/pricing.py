"""Model price table for cost estimates.

Fill in current numbers from the providers' pricing pages before publishing
cost comparisons — entries with ``None`` produce NaN cost (never a silent 0).
Prices are USD per 1M tokens.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPrice:
    """USD per 1M input/output tokens; None = unknown, cost becomes NaN."""

    input_per_mtok: float | None
    output_per_mtok: float | None


# As of 2026-08 — verify against the provider pricing pages before quoting.
PRICES: dict[str, ModelPrice] = {
    "gpt-5.4-mini": ModelPrice(None, None),
    "gpt-5.4-nano": ModelPrice(None, None),
    "gpt-5.4": ModelPrice(None, None),
    "claude-sonnet-4-6": ModelPrice(None, None),
    "gpt-realtime-2.1": ModelPrice(None, None),
    "gpt-4o-mini-transcribe": ModelPrice(None, None),
    "gpt-4o-mini-tts": ModelPrice(None, None),
}


def price_for(model: str) -> ModelPrice:
    """Look up a model's price, tolerating unknown models (NaN cost)."""
    return PRICES.get(model, ModelPrice(None, None))
