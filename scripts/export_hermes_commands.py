#!/usr/bin/env python3
"""Export safe, read-only metadata from Hermes' installed command registry."""
from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import re
import sys
from typing import Any

# The verdicts command_verdict() gives, and words worth asking it about.
_VERDICTS = ("read", "control", "refused")
_WORD_RE = re.compile(r"[a-z][a-z0-9_-]*\Z")
# Probed as "some other argument": a word no command takes as a subcommand.
_OTHER_ARGUMENT = "zz-other"
# Commands the dashboard does through a gateway RPC of this Hermes
# (scripts/hermes_helper.py gateway-rpc): command -> (the module whose
# handlers(connection) table has it, the RPC). An entry gets "gateway_rpc"
# only when that table has the RPC and the client API the helper dials with
# exists, so web chat offers the command only where the helper can run it.
_GATEWAY_RPCS = {
    "btw": ("gateway.session_tui_side", "prompt.btw"),
    "reload-mcp": ("gateway.session_ancillary", "reload.mcp"),
    "reload-skills": ("gateway.session_ancillary", "skills.reload"),
}
# The client API hermes_helper.py uses: discovery that never starts a
# gateway, and a dial to a discovered endpoint.
_HELPER_CLIENT_API = (
    ("hermes_cli.gateway_runtime", "discover_gateway_endpoint"),
    ("hermes_cli.gateway_client", "connect_gateway"),
    ("hermes_constants", "get_hermes_home"),
)


def _activate_hermes_runtime(agent_dir: str) -> None:
    """Load Hermes' dependency environment the way its generated launcher does."""
    sys.path.insert(0, agent_dir)
    import hermes_bootstrap  # noqa: F401  (activates the dependency environment)


def _gateway_verdicts() -> tuple[Any, dict[str, str], dict[str, str]] | None:
    """Hermes' own answer to "does an ACP (gateway viewer) session run this":
    gateway/session_commands.py's command_verdict(), which sorts a command into
    read / control / refused, the command sets it reads (as the name of the set
    a command is in), and acp_adapter/gateway_commands.py's ROUTES, the
    commands ACP answers itself (command -> the verb it uses). None for a
    Hermes without them (v0.22 and older ran ACP in-process): the dashboard
    then keeps its own list."""
    try:
        from acp_adapter.gateway_commands import ROUTES
        from gateway import session_commands as sessions
    except Exception:
        return None
    verdict = getattr(sessions, "command_verdict", None)
    if not callable(verdict) or not isinstance(ROUTES, dict):
        return None
    kinds: dict[str, str] = {}
    for kind, attribute in (
        ("prompt", "_PROMPT_COMMANDS"),
        ("handler", "_HANDLER_CONTROLS"),
        ("setting", "_SETTING_COMMANDS"),
        ("approval", "_APPROVAL_COMMANDS"),
        ("info", "_INFO_READS"),
        ("owner", "_OWNER_COMMANDS"),
        ("control", "_CONTROL_COMMANDS"),
        ("read", "_READ_COMMANDS"),
    ):
        for name in getattr(sessions, attribute, ()) or ():
            kinds.setdefault(str(name), kind)
    routes = {str(name): str(route[0]) if isinstance(route, tuple) and route else "acp" for name, route in ROUTES.items()}
    return verdict, kinds, routes


def _gateway_rpcs() -> dict[str, list[str]]:
    """The gateway RPC the dashboard does each _GATEWAY_RPCS command with,
    for those this Hermes has: by import and by its handlers table (built
    with no connection: it only names its handlers), never by version."""
    import importlib

    try:
        for module, attribute in _HELPER_CLIENT_API:
            if not callable(getattr(importlib.import_module(module), attribute, None)):
                return {}
    except Exception:
        return {}
    tables: dict[str, set[str]] = {}
    for module in {module for module, _rpc in _GATEWAY_RPCS.values()}:
        try:
            table = importlib.import_module(module).handlers(None)
        except Exception:
            continue
        if isinstance(table, dict):
            tables[module] = {str(method) for method, handler in table.items() if callable(handler)}
    return {
        name: [rpc] for name, (module, rpc) in _GATEWAY_RPCS.items() if rpc in tables.get(module, ())
    }


def _safe_verdict(verdict, name: str, arg: str) -> str:
    try:
        value = str(verdict(name, arg))
    except Exception:
        return "refused"
    return value if value in _VERDICTS else "refused"


def _probe_words(command) -> list[str]:
    """The first words worth asking command_verdict about: the command's
    subcommands, its desktop subcommands, and the words of its args hint
    ("[reset [--force]]" -> reset)."""
    words = [*getattr(command, "subcommands", ()), *(getattr(command, "desktop_subcommands", None) or ())]
    words.extend(re.findall(r"(?<![-\w])[a-z][a-z0-9_-]*", str(getattr(command, "args_hint", "") or "")))
    return [word for word in dict.fromkeys(str(value).lower() for value in words) if _WORD_RE.fullmatch(word)]


def _gateway_fields(command, gateway) -> dict[str, Any]:
    """What Hermes' gateway does with *command* on an ACP session (see
    _gateway_verdicts): the ROUTES verb ACP answers it with ("" if none),
    its verdict bare, by first word for the words its registry entry names,
    and with any other argument, and the command set it is in."""
    verdict, kinds, routes = gateway
    name = str(command.name)
    return {
        "acp_route": routes.get(name, ""),
        "verdict": _safe_verdict(verdict, name, ""),
        "arg_verdict": _safe_verdict(verdict, name, _OTHER_ARGUMENT),
        "subcommand_verdicts": {word: _safe_verdict(verdict, name, word) for word in _probe_words(command)},
        "gateway_kind": kinds.get(name, ""),
    }


def _surface_fields(command) -> dict[str, Any]:
    """The registry's mid-turn policy and desktop disposition, where this
    Hermes has them."""
    fields: dict[str, Any] = {}
    busy_policy = getattr(command, "busy_policy", None)
    if isinstance(busy_policy, str):
        fields["busy_policy"] = busy_policy
        fields["busy_handler"] = str(getattr(command, "busy_handler", None) or "")
    if hasattr(command, "desktop"):
        fields["desktop"] = str(getattr(command, "desktop", None) or "")
    desktop_subcommands = getattr(command, "desktop_subcommands", None)
    if desktop_subcommands is not None:
        fields["desktop_subcommands"] = [str(value) for value in desktop_subcommands]
    return fields


def _core_commands() -> list[dict[str, Any]]:
    from hermes_cli import commands as registry

    gateway = _gateway_verdicts()
    gateway_rpcs = _gateway_rpcs()
    exported: list[dict[str, Any]] = []
    for command in registry.COMMAND_REGISTRY:
        entry = {
            "name": str(command.name),
            "description": str(command.description),
            "category": str(command.category),
            "aliases": [str(value) for value in command.aliases],
            "args_hint": str(command.args_hint or ""),
            "subcommands": [str(value) for value in command.subcommands],
            "cli_only": bool(command.cli_only),
            "gateway_only": bool(command.gateway_only),
            "gateway_available": bool(registry._is_gateway_available(command)),
            "source": "core",
            **_surface_fields(command),
        }
        if gateway is not None:
            entry.update(_gateway_fields(command, gateway))
        if str(command.name) in gateway_rpcs:
            entry["gateway_rpc"] = gateway_rpcs[str(command.name)]
        exported.append(entry)

    known = {item["name"] for item in exported}
    for name, description, args_hint in registry._iter_plugin_command_entries():
        clean_name = str(name).lstrip("/")
        if not clean_name or clean_name in known:
            continue
        exported.append(
            {
                "name": clean_name,
                "description": str(description or "Plugin command"),
                "category": "Plugins",
                "aliases": [],
                "args_hint": str(args_hint or ""),
                "subcommands": [],
                "cli_only": False,
                "gateway_only": True,
                "gateway_available": True,
                "source": "plugin",
            }
        )
        known.add(clean_name)
    return exported


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hermes-agent",
        metavar="DIR",
        help="hermes-agent checkout to bootstrap first (run with Hermes' store Python -I)",
    )
    args = parser.parse_args(argv)
    try:
        # stdout carries only the JSON export; import-time chatter goes to stderr.
        with contextlib.redirect_stdout(sys.stderr):
            if args.hermes_agent:
                _activate_hermes_runtime(args.hermes_agent)
            commands = _core_commands()
        print(json.dumps({"version": 1, "commands": commands}, separators=(",", ":")))
    except Exception as exc:
        print(f"command registry export failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
