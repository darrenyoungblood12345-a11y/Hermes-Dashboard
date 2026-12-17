"""Current + historical model info, and model switching.

`hermes model` is an interactive picker (no scriptable args), so switching
uses the supported `hermes config set model.default <id>` instead. Fresh
chat subprocesses read config on start, so a switch applies from the next
dashboard message; the long-running gateway picks it up on its own schedule.

That only changes the model id, never the provider, base URL or API mode, and
config.yaml is global (chat, Discord, cron and the CLI all read it). So the
dashboard only switches between models of the configured provider; a model
from another provider is shown but refused, and `hermes model` in the CLI is
the way to change provider.
"""
import re
from datetime import datetime, timezone

from app.cache import ttl_cache
from app.config import load_config_yaml
from app.db import StateDbUnavailable, query_state_db
from app.hermes_cli import set_config

# ASCII only, and the first character must be a letter or digit: an id like
# "-h" would be read as an option by `hermes config set`. Keep this in step
# with the `pattern` of the "+ Add Model" input in templates/partials/model.html
# (a browser pattern's \w is ASCII too), which also lets through the spaces
# around an id that set_model strips.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][\w.\-/:]{1,119}$", re.ASCII)

FRIENDLY_MODEL_NAMES = {
    "gpt-5.5": "ChatGPT 5.5",
}

FRIENDLY_PROVIDER_NAMES = {
    "openai-codex": "OpenAI Codex / ChatGPT",
    "openrouter": "OpenRouter",
}

# Model id format of the providers above: OpenRouter ids are always
# "vendor/model" (openrouter/auto, deepseek/deepseek-v4-pro); Codex / ChatGPT
# ids never have a vendor prefix (gpt-5.5).
NAMESPACED_MODEL_IDS = {
    "openai-codex": False,
    "openrouter": True,
}

SWITCH_PROVIDER_HINT = 'No settings were changed. To switch provider, run "hermes model" in the Hermes CLI.'


class ModelProviderMismatch(ValueError):
    """The model id belongs to a different provider than the configured one."""


def friendly_model_name(model_id: str) -> str:
    return FRIENDLY_MODEL_NAMES.get(model_id, model_id)


def friendly_provider_name(provider_id: str) -> str:
    return FRIENDLY_PROVIDER_NAMES.get(provider_id, provider_id)


def _mismatch(model_id: str, provider: str, used_with: set[str]) -> tuple[str, str] | None:
    """Why `model_id` can't run on the configured `provider` as (label, reason),
    or None if it can: a short label for the model list, and the full reason
    for errors and warnings.

    `used_with` holds the billing providers of past sessions with this model.
    A model is refused when its id format, or a history only on other
    providers, says it belongs elsewhere. The id format is checked first, and
    the label never names the configured provider as where the model belongs:
    past sessions may have run it with that provider. With no provider
    configured there is nothing to check against.
    """
    if not provider:
        return None
    configured = friendly_provider_name(provider)
    namespaced = NAMESPACED_MODEL_IDS.get(provider)
    if namespaced is True and "/" not in model_id:
        return (
            f"no vendor/ prefix: not {configured} format",
            f"{configured} model ids look like vendor/model, so this is another provider's model.",
        )
    if namespaced is False and "/" in model_id:
        vendor_model_providers = ", ".join(
            friendly_provider_name(p) for p, ns in NAMESPACED_MODEL_IDS.items() if ns
        )
        return (
            f"vendor/model id: {vendor_model_providers} format",
            f"{configured} model ids have no vendor/ prefix, so this is another provider's model.",
        )
    # A provider the config names (providers.<name>, set as "custom:<name>")
    # is recorded on its sessions as plain "custom".
    recorded = "custom" if provider.startswith("custom:") else provider
    if used_with and provider not in used_with and recorded not in used_with:
        names = ", ".join(sorted(map(friendly_provider_name, used_with)))
        return f"used only with {names}", f"It has only been used with {names}, not {configured}."
    return None


def provider_mismatch(model_id: str, provider: str, used_with: set[str]) -> str | None:
    """Why `model_id` can't run on the configured `provider`, or None if it can
    (see _mismatch)."""
    mismatch = _mismatch(model_id, provider, used_with)
    return mismatch[1] if mismatch else None


def _providers_used_with(model_id: str) -> set[str]:
    try:
        rows = query_state_db(
            "SELECT DISTINCT billing_provider FROM sessions WHERE model = ? AND billing_provider != ''",
            (model_id,),
        )
    except StateDbUnavailable:
        return set()
    return {r["billing_provider"] for r in rows}


def set_model(model_id: str) -> None:
    model_id = model_id.strip()
    if not MODEL_ID_RE.match(model_id):
        raise ValueError(f"invalid model id: {model_id!r}")
    reason = provider_mismatch(model_id, get_current_model()["provider"], _providers_used_with(model_id))
    if reason:
        raise ModelProviderMismatch(f"{reason} {SWITCH_PROVIDER_HINT}")
    try:
        set_config("model.default", model_id, lambda: get_current_model()["default"] == model_id)
    finally:
        # Also when config.yaml doesn't hold it: the card shows what it holds.
        get_model_info.cache_clear()


def get_current_model() -> dict:
    """The configured default model/provider — config.yaml only, no database."""
    model_cfg = load_config_yaml().get("model") or {}
    if not isinstance(model_cfg, dict):
        # Tolerate a bare `model: <id>` instead of the usual mapping.
        model_cfg = {"default": str(model_cfg)}
    default_model = str(model_cfg.get("default") or "unknown")
    provider = str(model_cfg.get("provider") or "")
    return {
        "default": default_model,
        "display_name": friendly_model_name(default_model),
        "provider": provider,
        "provider_display": friendly_provider_name(provider),
        "api_mode": str(model_cfg.get("api_mode") or ""),
    }


@ttl_cache(60)
def get_model_info() -> dict:
    """The configured model, plus models from session history split into
    `available` (fit the configured provider, so the dashboard may switch to
    them) and `other_providers` (never switched to; each `mismatch` is a short
    label saying why it doesn't fit). `current_usage` is the current model's
    history entry (sessions, last_used), or None if it has no sessions.
    """
    try:
        rows = query_state_db(
            """
            SELECT model, COUNT(*) AS sessions, MAX(started_at) AS last_used,
                   GROUP_CONCAT(DISTINCT billing_provider) AS providers
            FROM sessions
            WHERE model IS NOT NULL
            GROUP BY model
            ORDER BY last_used DESC
            """
        )
    except StateDbUnavailable:
        rows = []  # no session history yet; the current model still comes from config
    current = get_current_model()
    current_mismatch = provider_mismatch(current["default"], current["provider"], set())
    current_usage = None
    available, other_providers = [], []
    for r in rows:
        used_with = {p for p in (r["providers"] or "").split(",") if p}
        mismatch = _mismatch(r["model"], current["provider"], used_with)
        label, reason = mismatch or (None, None)
        entry = {
            "id": r["model"],
            "display_name": friendly_model_name(r["model"]),
            "provider_display": ", ".join(sorted(map(friendly_provider_name, used_with)))
            or "provider not recorded",
            "mismatch": label,
            "sessions": r["sessions"],
            "last_used": datetime.fromtimestamp(r["last_used"], tz=timezone.utc)
            .astimezone().strftime("%Y-%m-%d"),
        }
        (other_providers if mismatch else available).append(entry)
        if r["model"] == current["default"]:
            current_mismatch, current_usage = reason, entry
    return {
        "current": current,
        "current_mismatch": current_mismatch,
        "current_usage": current_usage,
        "available": available,
        "other_providers": other_providers,
    }
