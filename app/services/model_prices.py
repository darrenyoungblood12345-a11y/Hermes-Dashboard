"""What each model costs per token: OpenRouter's public list prices.

Hermes prices a call when it makes it, and writes $0 for one a subscription
covered (Codex / ChatGPT) or whose provider it has no price for. Beside
millions of tokens that read as "every model costs the same, next to
nothing". The Cost card values that usage at the model's own list price.

The list is the one Hermes estimates from (its `agent/usage_pricing.py`): no
key needed, one price per model. It is not a bill: OpenRouter charges by the
upstream provider that served each call, and their prices for one model
differ several times over.
"""
import logging
import math

import httpx

from app.cache import swr_cache

logger = logging.getLogger(__name__)

MODELS_URL = "https://openrouter.ai/api/v1/models"
# The API's price field ($ per token) for each token counter Hermes keeps.
PRICE_FIELDS = {
    "input_tokens": "prompt",
    "output_tokens": "completion",
    "cache_read_tokens": "input_cache_read",
    "cache_write_tokens": "input_cache_write",
}
# Prices change a few times a year: a list from this morning is current, and
# one from last week still beats no value while OpenRouter can't be reached.
PRICES_FRESH_S = 6 * 3600
PRICES_MAX_STALE_S = 7 * 86_400
# The card polls every 45 s: a failed fetch isn't retried by each poll.
PRICES_ERROR_S = 300


def _per_million(raw) -> float | None:
    """A $-per-token price as $ per 1M tokens. None for no price: a missing
    field, or OpenRouter's "-1" for a price that varies (openrouter/auto)."""
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        return None
    # Rounded: "0.0000001" x 1M is 0.09999999999999999 in floats.
    return round(rate * 1_000_000, 6) if math.isfinite(rate) and rate >= 0 else None


@swr_cache(PRICES_FRESH_S, PRICES_MAX_STALE_S, error_seconds=PRICES_ERROR_S)
def fetch_model_prices() -> dict[str, dict[str, float | None]]:
    """Every listed model's $ per 1M tokens, by token counter."""
    response = httpx.get(MODELS_URL, timeout=5)
    response.raise_for_status()
    return {
        model["id"]: {
            counter: _per_million((model.get("pricing") or {}).get(field))
            for counter, field in PRICE_FIELDS.items()
        }
        for model in response.json()["data"]
        if isinstance(model, dict) and model.get("id")
    }


def model_prices() -> dict[str, dict[str, float | None]]:
    """The price list, or {} when it can't be had (offline): usage then shows
    without a list-price value rather than not at all."""
    try:
        return fetch_model_prices()
    except Exception as exc:
        logger.info("Model prices unavailable: %s", exc)
        return {}


def list_price(model: str | None, prices: dict) -> tuple[str, dict] | None:
    """The listed model `model` names, with its rates; None for no price.

    Hermes names a Codex / ChatGPT model without its vendor (gpt-6.1-sol);
    the list has it as openai/gpt-6.1-sol. So an id that isn't listed is the
    one listed model ending in "/<id>". None or several is no price: a guess
    would be another model's price, the mistake this module is here to end.
    """
    if not model:
        return None
    matches = [model] if model in prices else [listed for listed in prices if listed.endswith(f"/{model}")]
    if len(matches) != 1:
        return None
    rates = prices[matches[0]]
    if rates["input_tokens"] is None or rates["output_tokens"] is None:
        return None
    return matches[0], rates


def list_value(tokens: dict, rates: dict) -> float:
    """`tokens` at `rates`, in $. A model with no cache price has no cache
    discount: its cached input bills as input."""
    return sum(
        (tokens.get(counter) or 0) * (rates[counter] if rates[counter] is not None else rates["input_tokens"])
        for counter in PRICE_FIELDS
    ) / 1_000_000
