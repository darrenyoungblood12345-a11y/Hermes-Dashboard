"""Agent-wide reasoning effort setting (agent.reasoning_effort).

Hermes has no per-invocation effort flag (verified in v0.18.2 and upstream),
so the dashboard reads and writes the agent-level setting via the supported
`hermes config set` CLI. Each dashboard chat turn spawns a fresh process, so
a change applies from the next message. Note: this also affects other
non-cron Hermes surfaces (Discord/terminal chats).
"""
import yaml

from app.agent_context import path_for
from app.config import CONFIG_YAML_PATH
from app.hermes_cli import set_config

# "off" is the UI label for reasoning disabled; the rest are Hermes's
# VALID_REASONING_EFFORTS (hermes_constants.py).
EFFORT_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
# Hermes's parse_reasoning_effort: unset or "" means no level (Hermes uses its
# default); only none/false/disabled turn reasoning off.
DEFAULT_EFFORT = "default"
# What the select offers: "default" first, so a picked level can be undone.
EFFORT_CHOICES = [DEFAULT_EFFORT, *EFFORT_LEVELS]
CONFIG_TO_UI = {"none": "off", "false": "off", "disabled": "off"}
# "off" writes "false": `hermes config set` turns false/no/off into YAML false,
# which Hermes reads as disabled. It turns "none" into YAML null, which Hermes
# reads like an unset key, so writing "none" turned reasoning back on.
# "default" writes "", which Hermes reads like an unset key (as its own
# delegation.reasoning_effort: "" means inherit). Unlike `hermes config unset`,
# it also succeeds when the key is already absent.
UI_TO_CONFIG = {"off": "false", DEFAULT_EFFORT: ""}


def get_reasoning_effort() -> str:
    """Current effort as a UI value. Reads config.yaml fresh (uncached) so the
    dropdown always reflects reality, including changes made outside the
    dashboard (e.g. the /reasoning REPL command)."""
    try:
        config = yaml.safe_load(path_for(CONFIG_YAML_PATH, "config.yaml").read_text()) or {}
    except Exception:
        config = {}
    agent_cfg = config.get("agent") or {}
    value = agent_cfg.get("reasoning_effort")
    if value is None or value is True:
        return DEFAULT_EFFORT
    raw = str(value).strip().lower()  # YAML false -> "false" -> off
    return CONFIG_TO_UI.get(raw, raw or DEFAULT_EFFORT)


def set_reasoning_effort(effort: str) -> str:
    """Set the agent-wide effort via `hermes config set`. Returns the applied
    UI value. Raises ValueError on anything outside EFFORT_CHOICES, and
    RuntimeError when the CLI fails or config.yaml doesn't hold the level
    afterwards (read as get_reasoning_effort reads it)."""
    effort = effort.strip().lower()
    if effort not in EFFORT_CHOICES:
        raise ValueError(f"invalid effort level: {effort!r}")
    set_config(
        "agent.reasoning_effort", UI_TO_CONFIG.get(effort, effort),
        lambda: get_reasoning_effort() == effort,
    )
    return effort
