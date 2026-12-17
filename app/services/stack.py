"""Everything plugged into the Hermes ecosystem: platforms, tools, integrations, accounts."""
from app.cache import ttl_cache
from app.config import HERMES_HOME, load_config_yaml
from app.deps import plural
from app.services.model import friendly_provider_name
from app.services.platforms import env_key_names, get_platform_statuses

ENV_PATH = HERMES_HOME / ".env"

ACCOUNT_ENV_MARKERS = [
    ("OpenRouter", "OPENROUTER"),
    ("Anthropic", "ANTHROPIC"),
    ("OpenAI", "OPENAI"),
    ("GitHub", "GITHUB"),
]
# The markers' spellings name the same providers' ids (anthropic → Anthropic).
ACCOUNT_DISPLAY_NAMES = {name.lower(): name for name, _ in ACCOUNT_ENV_MARKERS}


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _names(value) -> list:
    """A config list of names; tolerate a bare string or junk."""
    if isinstance(value, str):
        return [value]
    return list(value) if isinstance(value, list) else []


def _model_providers(config: dict) -> list[str]:
    """Providers Hermes routes model calls to: model.provider, then each
    fallback_providers[].provider. OAuth providers (openai-codex) keep no
    .env key, so the .env markers alone miss the account doing most work."""
    fallbacks = config.get("fallback_providers")
    entries = [config.get("model"), *(fallbacks if isinstance(fallbacks, list) else [])]
    providers = (str(_mapping(entry).get("provider") or "").strip() for entry in entries)
    return [p for p in providers if p and p != "auto"]


def _account_name(provider: str) -> str:
    """A provider id's display name: its friendly name, else the .env marker's
    spelling, else the id with a capital first letter (deepseek → Deepseek)."""
    friendly = friendly_provider_name(provider)
    if friendly != provider:
        return friendly
    return ACCOUNT_DISPLAY_NAMES.get(provider.lower()) or provider[:1].upper() + provider[1:]


def _accounts(config: dict, env_keys: set[str]) -> list[dict]:
    names = [_account_name(p) for p in _model_providers(config)]
    names += [name for name, marker in ACCOUNT_ENV_MARKERS if any(marker in key for key in env_keys)]
    unique = {}
    for name in names:
        unique.setdefault(name.lower(), name)  # openrouter in config + OPENROUTER_API_KEY: one row
    return [{"name": name, "status": "connected"} for name in unique.values()]


@ttl_cache(30)
def get_stack() -> dict:
    config = load_config_yaml()
    env_keys = env_key_names(ENV_PATH)

    toolsets = _names(config.get("toolsets"))
    disabled = {str(t) for t in _names(_mapping(config.get("agent")).get("disabled_toolsets"))}
    tools = [
        {"name": str(t), "status": "connected" if str(t) not in disabled else "configured_offline"}
        for t in toolsets
    ]

    integrations = []
    # Hermes keeps its MCP servers in mcp_servers (hermes_cli/mcp_config.py);
    # `mcp:` holds only settings such as auto_reload_on_config_change.
    mcp_servers = _mapping(config.get("mcp_servers"))
    if mcp_servers:
        count = len(mcp_servers)
        integrations.append({"name": f"{count} MCP {plural(count, 'server')}", "status": "connected"})
    plugins = _names(_mapping(config.get("plugins")).get("enabled"))
    for plugin in plugins:
        integrations.append({"name": f"Plugin: {plugin}", "status": "connected"})
    if not integrations:
        integrations.append({"name": "No integrations configured", "status": "not_configured"})

    accounts = _accounts(config, env_keys) or [{"name": "No external accounts", "status": "not_configured"}]

    return {
        "platforms": get_platform_statuses(),
        "tools": tools or [{"name": "Default toolset", "status": "connected"}],
        "integrations": integrations,
        "accounts": accounts,
    }
