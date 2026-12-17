"""What a mirror keeps of another agent's config.yaml.

The collector (agent_collector.scrub_config) already cut the file down and
replaced what looked like a secret, without a YAML parser. Here the text is
parsed and only the settings the dashboard's cards read are written out, each
named below: anything else the file held never reaches this machine's disk.
"""
import re
from urllib.parse import urlsplit, urlunsplit

import yaml

SET = "[set]"
PLATFORM_FLAGS = ("enabled",)
# Shown as "has a credential", never as the credential (platforms._settings).
PLATFORM_CREDENTIALS = ("token", "api_key")
# What stands before a URL's host. Cut before the URL is parsed: the
# collector's "[set]" there reads to urlsplit as a bad IPv6 host.
_USERINFO = re.compile(r"(?<=://)[^/?#]*@")


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _plain(value):
    """A scalar setting as it is; anything nested is dropped."""
    return value if isinstance(value, (str, int, float, bool)) or value is None else None


def _names(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value if isinstance(item, (str, int, float))] if isinstance(value, list) else []


def _bare_url(value) -> str:
    """A base URL without credentials or a query string in it."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        parts = urlsplit(_USERINFO.sub("", value, count=1))
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = host + (f":{parts.port}" if parts.port else "")
    except ValueError:
        return ""
    return urlunsplit((parts.scheme, netloc, parts.path, "", "")) if parts.scheme and netloc else ""


def _model(value):
    if not isinstance(value, dict):
        return str(value) if isinstance(value, (str, int, float)) else None
    kept = {key: _plain(value.get(key)) for key in ("default", "model", "provider", "api_mode") if key in value}
    if _bare_url(value.get("base_url")):
        kept["base_url"] = _bare_url(value.get("base_url"))
    return kept


def _platforms(value) -> dict:
    platforms = {}
    for platform_id, entry in _mapping(value).items():
        if not isinstance(platform_id, str) or not isinstance(entry, dict):
            continue
        kept = {key: _plain(entry[key]) for key in PLATFORM_FLAGS if key in entry}
        kept.update({key: SET for key in PLATFORM_CREDENTIALS if entry.get(key)})
        platforms[platform_id] = kept
    return platforms


def project(config: dict) -> dict:
    """The settings the dashboard reads of *config*, and nothing else."""
    kept = {}
    if "model" in config:
        kept["model"] = _model(config["model"])
    fallbacks = config.get("fallback_providers")
    if isinstance(fallbacks, list):
        kept["fallback_providers"] = [
            {key: _plain(entry.get(key)) for key in ("provider", "model") if key in entry}
            for entry in fallbacks if isinstance(entry, dict)
        ]
    memory = _mapping(config.get("memory"))
    limits = {key: _plain(memory[key]) for key in ("memory_char_limit", "user_char_limit") if key in memory}
    if limits:
        kept["memory"] = limits
    if "toolsets" in config:
        kept["toolsets"] = _names(config["toolsets"])
    agent = _mapping(config.get("agent"))
    agent_kept = {}
    if "disabled_toolsets" in agent:
        agent_kept["disabled_toolsets"] = _names(agent["disabled_toolsets"])
    if "reasoning_effort" in agent:
        agent_kept["reasoning_effort"] = _plain(agent["reasoning_effort"])
    if agent_kept:
        kept["agent"] = agent_kept
    servers = _mapping(config.get("mcp_servers"))
    if servers:
        kept["mcp_servers"] = {str(name): {} for name in servers}
    plugins = _names(_mapping(config.get("plugins")).get("enabled"))
    if plugins:
        kept["plugins"] = {"enabled": plugins}
    platforms = _platforms(config.get("platforms"))
    if platforms:
        kept["platforms"] = platforms
    gateway_platforms = _platforms(_mapping(config.get("gateway")).get("platforms"))
    if gateway_platforms:
        kept["gateway"] = {"platforms": gateway_platforms}
    return kept


def project_config(text: str) -> str:
    """The mirror's config.yaml for the collected *text*. ValueError when it
    isn't a YAML mapping: the mirror then keeps the config it had."""
    try:
        config = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError) as error:  # ValueError: a date like 2026-99-99
        raise ValueError(f"config.yaml could not be parsed: {str(error)[:200]}") from error
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("config.yaml is not a mapping")
    return yaml.safe_dump(project(config), sort_keys=True, default_flow_style=False)
