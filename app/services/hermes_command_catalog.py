"""Validated Hermes registry loading and dashboard autocomplete catalog building."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
import json
import logging
import re
import shlex
import subprocess
import threading
import time
from typing import Any

from app import hermes_cli


LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXPORT_SCRIPT = PROJECT_ROOT / "scripts" / "export_hermes_commands.py"
REGISTRY_CACHE_SECONDS = 60.0
# A failed export is remembered so page loads and slash sends do not respawn
# Hermes (and re-log the same warning) on every request.
REGISTRY_FAILURE_CACHE_SECONDS = 300.0
# A cold start imports Hermes' dependency environment; leave it headroom.
REGISTRY_EXPORT_TIMEOUT_SECONDS = 15.0
_CACHE: tuple[float, list[dict[str, Any]]] | None = None  # the last good export
_FAILURE: tuple[float, str] | None = None  # the last export, if it failed
_REFRESH: threading.Thread | None = None  # a stale registry's export, while it runs
_LOCK = threading.Lock()
_LAUNCHER_MAX_DEPTH = 4
_LAUNCHER_AGENT_PATH_RE = re.compile(
    r"""sys\.path\.insert\(\s*0\s*,\s*(['"])(?P<path>[^'"]+)\1\s*\)"""
)
_LAUNCHER_BOOTSTRAP_RE = re.compile(r"(?:^|;)\s*import\s+hermes_bootstrap\b", re.MULTILINE)
_REQUIRED_ENTRY_FIELDS = {
    "name": str,
    "description": str,
    "category": str,
    "aliases": list,
    "args_hint": str,
    "subcommands": list,
    "cli_only": bool,
    "gateway_only": bool,
    "gateway_available": bool,
    "source": str,
}
# What a newer exporter adds per command (scripts/export_hermes_commands.py),
# each only where the Hermes it ran under has it: the registry's mid-turn
# policy and desktop disposition, and from Hermes v0.23 its gateway's own
# verdict on an ACP session (see command_policy). A field of the wrong shape
# is dropped, not the command.
_VERDICTS = frozenset({"read", "control", "refused"})
_BUSY_POLICIES = frozenset({"dispatch", "reject", "interrupt_then_dispatch"})
_OPTIONAL_ENTRY_FIELDS = {
    "busy_policy": str,
    "busy_handler": str,
    "desktop": str,
    "desktop_subcommands": list,
    "acp_route": str,
    "verdict": str,
    "arg_verdict": str,
    "subcommand_verdicts": dict,
    "gateway_kind": str,
    # The gateway calls this Hermes offers an app for a command its ACP
    # doesn't run (Hermes v0.23.2: "prompt.btw" on /btw, "reload.mcp",
    # "skills.reload"); see GATEWAY_RPC_COMMANDS.
    "gateway_rpc": list,
}
# Command names and aliases. Hermes registers underscore spellings of
# hyphenated names (/reload_mcp for /reload-mcp), and plugin names may use them.
_COMMAND_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_SKIPPED_ENTRIES: set[str] = set()  # registry entries already logged as skipped
# `/commands` lists the catalog this many entries per page.
COMMANDS_PAGE_SIZE = 20
# The session sources `/insights --source` accepts (slash_commands.py checks
# it; the autocomplete flags anything else before it is sent).
INSIGHTS_SOURCE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}"
# Commands whose arguments slash_commands.py reads with shlex.split, where
# quotes group a word and are dropped: `/insights --source "cli"` is
# `--source cli`. The catalog marks them (shell_quoting) so the autocomplete
# reads them the same way; it splits other arguments on whitespace.
SHELL_QUOTING_COMMANDS = frozenset({"insights"})

# Argument hints here are what web chat accepts (slash_commands.py); for the
# commands it answers itself that is narrower than the registry's CLI hints.
_FALLBACK_COMMANDS = (
    ("help", "Show dashboard slash-command help.", "", (), ()),
    ("commands", "List supported slash commands.", "[page]", ("cmds",), ()),
    ("status", "Show dashboard/Hermes status.", "", (), ()),
    ("usage", "Show conversation/session usage counts.", "", (), ()),
    (
        "model",
        "Show or set the global default model (new chats, Discord, cron and the CLI).",
        "[model [--global] | --refresh]",
        (),
        (),
    ),
    ("reasoning", "Show reasoning effort (read-only in web chat).", "", (), ()),
    ("insights", "Show usage insights and analytics.", "[days] [--source SOURCE]", (), ()),
    (
        "cron",
        "Show scheduled cron jobs; pause, resume, run or remove one.",
        "[list|pause|resume|run|remove] [job]",
        (),
        ("list", "pause", "resume", "run", "remove"),
    ),
    ("skills", "Show installed skills.", "", (), ()),
    ("tools", "Explain dashboard tool management.", "", (), ()),
    # Hermes's /clear resets the session in place, like its /new: in web chat
    # it is an alias of /new (LOCAL_ALIAS_COMMANDS).
    ("new", "Clear the current dashboard chat session.", "", ("reset", "clear"), ()),
    ("stop", "Stop this chat's run in progress, like its Stop button.", "", (), ()),
    ("retry", "Explain retry support for dashboard chat.", "", (), ()),
    ("undo", "Explain undo support for dashboard chat.", "", (), ()),
    (
        "queue",
        "Queue a prompt to run after the current turn; list, edit N, rm N, move A B and clear manage "
        "this chat's queue.",
        "<prompt>",
        ("q",),
        (),
    ),
    # Hermes v0.23 refuses these for an app attached to a session (its ACP);
    # web chat does them itself (web_chat_commands.py), with Hermes's own
    # description and arguments (WEB_CHAT_COMMANDS).
    ("agents", "Show active agents and running tasks", "", ("tasks",), ()),
    ("save", "Export the current conversation (bare /save shows usage)", "<json|md|html> [filename] [redact]",
     (), ()),
    ("branch", "Branch the current session (new thread on Discord/Telegram/Slack/Matrix; --here stays here)",
     "[--here] [name]", ("fork",), ()),
    ("bg", "Run a prompt in a separate background session", "<prompt>", (), ()),
    ("btw", "Ask a side question about the current conversation without interrupting it", "<question>", (), ()),
    ("sessions", "Browse and resume previous sessions", "", (), ()),
    ("resume", "Resume a previously-named session", "[name]", (), ()),
    # Web chat's own versions of Hermes commands it otherwise couldn't run
    # (WEB_VERSION_COMMANDS, HERMES_SIDE_COMMANDS), with Hermes's description
    # and the arguments web chat takes (WEB_ARGS_HINTS): they work with any
    # Hermes, so an older export, or none, still lists them.
    ("approve", "Approve a pending dangerous command", "[all] [session|always]", (), ()),
    ("deny", "Deny a pending dangerous command (optionally with a reason)", "[all] [reason]", (), ()),
    ("copy", "Copy the last assistant response to clipboard", "[N]", (), ()),
    ("paste", "Attach clipboard image from your clipboard", "", (), ()),
    ("image", "Attach a local image file for your next prompt", "", (), ()),
    ("history", "Show conversation history", "[N]", (), ()),
    ("timestamps", "Toggle [HH:MM] timestamps on messages and /history", "[on|off|status]", ("ts",), ()),
    ("config", "Show current configuration", "[section]", (), ()),
    ("plugins", "List installed plugins and their status", "", (), ()),
    ("restart", "Gracefully restart the gateway after draining active runs", "", (), ()),
    ("update", "Update Hermes Agent to the latest version", "", (), ()),
    ("rollback", "List or restore filesystem checkpoints (restores keep your hand-edits; --all overrides)",
     "[N] [--all]", (), ()),
    ("export", "Export a profile (config, skills, theme) to a shareable archive", "[profile]", (), ()),
    ("profile", "Show active profile info.", "", (), ()),
    ("debug", "Show debug-report guidance.", "", (), ()),
    # The other commands web chat sends on to Hermes (ACP_COMMANDS), with
    # Hermes' own aliases, so that without the registry the menu still offers
    # them and the send still resolves /s, /v, /ctx and /compact.
    ("steer", "Inject a message after the next tool call without interrupting", "<prompt>", ("s",), ()),
    (
        "compress",
        "Compress conversation context (add 'here [N]' to keep recent N turns; --preview shows what would happen)",
        "[here [N] | focus topic | --preview|--dry-run]",
        ("compact",),
        (),
    ),
    ("context", "Show current ACP conversation context usage.", "", ("ctx",), ()),
    ("version", "Show Hermes Agent version", "", ("v",), ()),
)


# Dashboard commands with concrete local execution branches in
# run_dashboard_slash_command. Guidance-only commands are kept apart: web chat
# answers them with what to use instead, but doesn't run them. These two sets
# and ACP_COMMANDS are what web chat does with a Hermes that has no gateway
# verdicts in its export (v0.22 and older, or no export at all); with them
# (v0.23), command_policy reads the verdicts and GATEWAY_* below instead.
DASHBOARD_COMMANDS = {
    "help",
    "commands",
    "status",
    "usage",
    "model",
    "reasoning",
    "insights",
    "cron",
    "skills",
    "tools",
    "new",
    "profile",
    "stop",
    "agents",
    "save",
    "branch",
    "bg",
    "sessions",
    "resume",
    # Web chat's own versions (WEB_VERSION_COMMANDS), and the Hermes-side
    # commands that work with any Hermes (HERMES_SIDE_COMMANDS).
    "approve",
    "deny",
    "copy",
    "paste",
    "image",
    "history",
    "timestamps",
    "config",
    "plugins",
    "restart",
    "update",
    "rollback",
    "export",
}

# /btw without the gateway call it needs (GATEWAY_RPC_COMMANDS) says why not.
GUIDANCE_ONLY_COMMANDS = {"retry", "undo", "debug", "btw"}

# Web chat's own versions of Hermes commands that its gateway keeps to the
# CLI or Discord (the user's choice, 2026-11-18): /approve and /deny answer
# the run's approval cards, as their buttons do; /history lists the chat's
# exchanges and /config shows config.yaml, read-only and redacted; /copy,
# /paste, /image and /timestamps do in the browser what the terminal's do
# (web_chat_commands.py, chat.js). Terminal cosmetics (/skin, /statusbar,
# /quit, ...) and Discord's own commands stay refused.
WEB_VERSION_COMMANDS = frozenset({"approve", "deny", "copy", "paste", "image", "history", "timestamps", "config"})
# Done through Hermes's own runtime on this machine (hermes_side_commands.py):
# a side question, the reloads, the gateway's restart, Hermes's update,
# checkpoints, a profile's export, the plugin list and the disk-cleanup plugin.
HERMES_SIDE_COMMANDS = frozenset(
    {"btw", "reload-mcp", "reload-skills", "disk-cleanup", "restart", "rollback", "update", "export", "plugins"}
)
# ... these three only where Hermes's gateway offers an app the call they
# need (the export's gateway_rpc, Hermes v0.23.2); else web chat refuses them
# and says why (/btw with what to use instead: GUIDANCE_MARKDOWN).
GATEWAY_RPC_COMMANDS = frozenset({"btw", "reload-mcp", "reload-skills"})
# Plugin commands web chat runs (other plugins' are Discord's: PLUGIN_REFUSAL).
PLUGINS_RUN_HERE = frozenset({"disk-cleanup"})

# Hermes v0.23 refuses these for an app attached to a session (its ACP; the
# registry export's verdict "refused", or /branch's "use your editor's fork
# session action"), so web chat does them itself (web_chat_commands.py): it
# exports a chat, forks it over ACP session/fork, runs a prompt in a chat of
# its own, lists what runs, and finds and opens past chats; and the commands
# above. The menu shows Hermes's own description for them, and the arguments
# web chat takes (_with_local_metadata, WEB_ARGS_HINTS).
WEB_CHAT_COMMANDS = frozenset(
    {"agents", "save", "branch", "bg", "sessions", "resume"} | WEB_VERSION_COMMANDS | HERMES_SIDE_COMMANDS
)
# The arguments web chat takes for one of those, where they differ from
# Hermes's args hint (its typed arguments: COMMAND_ARGUMENT_OVERRIDES).
WEB_ARGS_HINTS = {
    "approve": "[all] [session|always]",
    "deny": "[all] [reason]",
    "copy": "[N]",
    "image": "",
    "history": "[N]",
    "timestamps": "[on|off|status]",
    "config": "[section]",
    "plugins": "",
    "rollback": "[N] [--all]",
    "export": "[profile]",
    "disk-cleanup": "[status|dry-run|quick|deep|track|forget|help]",
}
# Forms of those web chat refuses, whatever follows the command: why.
WEB_REFUSED_FORMS = {
    "plugins": "Web chat lists plugins. Update them, or turn auto-update on or off, in the Hermes CLI "
               "(`/plugins update` there).",
    "image": "`/image <path>` would attach a file from the machine Hermes runs on. Web chat attaches files "
             "from your browser: `/image` alone opens the file picker, as Attach does.",
}

# Registry commands that are an alias of another web chat command here
# (slash_commands.py ALIASES), listed under it rather than on a row of their
# own: Hermes's /clear resets the session in place, as its /new does.
LOCAL_ALIAS_COMMANDS = {"clear": "new"}

# Commands web chat answers from the chat's own runs (routers/chat.py), never
# sent to Hermes: /stop stops the chat's run in progress, as its Stop button
# does (Hermes's own /stop interrupts the run in the chat it is sent from).
CHAT_RUN_COMMANDS = {"stop"}

# Web chat answers these itself, so the catalog shows its description and
# arguments, not the registry's: e.g. Hermes' `/usage reset` gets "Usage is
# read-only" here, and web chat's `/model <id>` always sets the global default.
# /queue too: web chat answers its list/edit/rm/move/clear forms itself and
# sends Hermes only `/queue <prompt>`. Their aliases are added to the
# registry's, for the send (get_command_aliases) as for the menu.
_LOCAL_METADATA = {
    name: (description, args_hint, aliases, subcommands)
    for name, description, args_hint, aliases, subcommands in _FALLBACK_COMMANDS
    if name in DASHBOARD_COMMANDS | GUIDANCE_ONLY_COMMANDS | CHAT_RUN_COMMANDS | {"queue"}
}

# Commands implemented by the installed ACP agent of a Hermes without gateway
# verdicts (v0.22's in-process ACP adapter). Keep this exact: registry
# membership alone does not mean that ACP bridge can execute a command.
ACP_COMMANDS = {
    "help",
    "model",
    "tools",
    "context",
    "reset",
    "compress",
    "steer",
    "queue",
    "version",
}


# --- Hermes v0.23: what web chat sends to its gateway, answers, or refuses ---
#
# On v0.23 `hermes acp` is a viewer of Hermes's gateway. ACP answers the
# commands in its ROUTES itself, and the gateway's slash.exec runs every other
# registry command or refuses it by name (tasks/round12-commands.md §1). The
# export carries that verdict (acp_route, verdict, subcommand_verdicts);
# these sets are where web chat differs from sending a command as typed.

# Answered here whatever Hermes would do. Web chat's own views of Hermes
# state: /help and /commands (they say what runs in web chat), /insights,
# /cron (Hermes refuses its writes to any app attached to a session),
# /profile, /skills' list (its review forms go to Hermes), and /model, which
# sets the global default (Hermes's ACP /model switches this session only).
# /new and /clear: Hermes resets the session in place, a new child session
# under the same key; web chat's /new starts a new chat and leaves the old
# one under Past sessions. /stop is the Stop button's. (/btw and the reloads
# only with the gateway's call for them, and the disk-cleanup plugin as a
# plugin: _gateway_policy.)
GATEWAY_LOCAL_COMMANDS = frozenset(
    {"help", "commands", "model", "insights", "cron", "profile", "skills", "new", "clear", "stop"}
    | (WEB_CHAT_COMMANDS - GATEWAY_RPC_COMMANDS - PLUGINS_RUN_HERE)
)
# Hermes runs these on an ACP session, but they make no sense in web chat.
GATEWAY_REFUSED_COMMANDS = {
    "voice": "Web chat has no audio: voice mode works in the Hermes CLI and desktop app.",
    "busy": "Web chat decides itself what a message sent while Hermes works does.",
    "verbose": "Web chat shows every tool call on the run's timeline already.",
    "login": "Signing in is a credential flow: run it in the Hermes CLI or desktop app.",
}
# Where to go instead, for commands Hermes doesn't run for web chat.
REFUSAL_HINTS = {
    "palette": "Type / in the chat box: this menu is the palette.",
    "rewind": "/undo [N] removes the last N turns here.",
}
# A plugin's command is a messaging-gateway command: v0.23's ACP sends text
# that isn't a registry command to the agent as a message.
PLUGIN_REFUSAL = "Hermes runs plugin commands in Discord: to web chat's connection it would be an ordinary message."


def rpc_refusal(name: str) -> str:
    """Why web chat refuses a GATEWAY_RPC_COMMANDS command its Hermes's
    gateway has no call for."""
    return (f"This Hermes doesn't offer /{name} to web chat: its gateway has no call for it. "
            "Use it in the Hermes CLI or Discord.")


# Commands that stop the run in progress: the menu lists them after the others
# a prefix matches ("/st" highlights /steer), as one taken by mistake would
# stop the run (chat.js slashCommandListingOrder).
INTERRUPT_COMMANDS = frozenset({"stop"})

# Forwarded commands that run differently in a chat with no Hermes session
# yet: answered here (Hermes would need a new, empty session to answer),
# and those that make no sense there at all.
LOCAL_IN_NEW_CHAT = frozenset({"status", "usage", "reasoning", "tools"})
NEEDS_SESSION = frozenset({"title", "undo", "retry", "discard", "compress"})
# Hermes rewinds the chat's session for these: the chat reloads its history
# once the run ends (chat.js), so the exchange Hermes removed leaves the screen.
RELOADS_HISTORY = frozenset({"undo", "retry"})
# Hermes answers these with a turn (its slash.exec "send", ACP's /retry and
# /queue): the reply is the agent's Markdown, not the command's own lines.
TURN_COMMANDS = frozenset({"retry", "queue", "steer", "goal", "loop", "heartbeat"})


def _first_word(args: str) -> str:
    words = args.split(maxsplit=1)
    return words[0].lower() if words else ""


def _writes_globally(args: str) -> bool:
    """Whether Hermes reads `--global` in /reasoning's or /fast's arguments,
    as its _parse_reasoning_command_args does (gateway/run_config_loaders.py):
    an em dash is `--` (a phone's smart dashes type one for `--`), and the
    words split as a shell splits them, so `"--global"` is the flag. /fast
    lowercases its arguments first; any case asks here, which for /reasoning
    is stricter than Hermes, the safe side. A plain split is checked too."""
    text = args.strip().replace("—", "--")
    try:
        words = shlex.split(text)
    except ValueError:
        words = []
    return any(word.casefold() == "--global" for word in [*words, *text.split()])


def _sets_write_approval(args: str) -> bool:
    """`/skills approval <on|off>` or `/memory approval <on|off>` (`mode` is
    Hermes's older word for it): a value sets `<section>.write_approval` in
    config.yaml (hermes_cli/write_approval_commands.py _set_approval)."""
    words = args.split()
    return len(words) >= 2 and words[0].lower() in {"approval", "mode"}


# Asked before they are sent (slash_commands: the answer's button sends it):
# the form that asks, and what it does.
CONFIRMS: dict[str, tuple[Any, str]] = {
    "yolo": (
        lambda args: True,
        "`/yolo` turns YOLO mode on (or off again) for this chat's session. While it is on, Hermes "
        "runs dangerous commands without asking first: no approval cards.",
    ),
    "approvals": (
        lambda args: bool(args.strip()),
        "`/approvals <mode>` changes when Hermes asks before it runs a dangerous command: `manual` "
        "asks every time, `smart` lets Hermes judge, `off` never asks.",
    ),
    "autoprune": (
        lambda args: _first_word(args) not in {"", "status"},
        "`/autoprune on` makes Hermes delete ended sessions older than its retention period once a "
        "day; `off` and `later` change that choice.",
    ),
    "debug": (
        lambda args: "local" not in {word.lower() for word in args.split()},
        "`/debug` uploads a debug report (system information and log tails) to a public paste "
        "service and answers with shareable links. `/debug local` shows a redacted report here "
        "instead, with nothing uploaded.",
    ),
    "reasoning": (
        _writes_globally,
        "`--global` writes the reasoning effort to config.yaml: the default for every chat, Discord, "
        "cron and the CLI. Without it, `/reasoning` changes this chat only.",
    ),
    "fast": (
        _writes_globally,
        "`--global` writes fast mode to config.yaml, for every chat. Without it, `/fast` changes "
        "this chat only.",
    ),
    # Hermes writes these to config.yaml for every chat, Discord, cron and the
    # CLI whatever chat they are sent from. (/footer from web chat writes only
    # the local surfaces' display setting, `display.platforms.cli`.)
    "skills": (
        _sets_write_approval,
        "`/skills approval on|off` turns Hermes's review of skill writes on or off for the whole profile "
        "(`skills.write_approval` in config.yaml): while it is off, Hermes creates and changes skills "
        "without asking, from every chat, Discord, cron and the CLI.",
    ),
    "memory": (
        _sets_write_approval,
        "`/memory approval on|off` turns Hermes's review of memory writes on or off for the whole profile "
        "(`memory.write_approval` in config.yaml): while it is off, Hermes saves to its memory without "
        "asking, from every chat, Discord, cron and the CLI.",
    ),
    "codex-runtime": (
        lambda args: bool(args.strip()),
        "`/codex-runtime <runtime>` writes how Hermes runs OpenAI models (`model.openai_runtime`) to "
        "config.yaml: for every chat, Discord, cron and the CLI. Without a value it shows the current one.",
    ),
    "personality": (
        lambda args: bool(args.strip()),
        "`/personality <name>` writes Hermes's personality (`display.personality`) to config.yaml: it "
        "takes it in every chat, Discord, cron and the CLI (`none` clears it). Without a name it lists them.",
    ),
}

# The menu's note for a forwarded command, where there is more to say than
# that it goes to Hermes.
FORWARD_NOTES = {
    "retry": "Hermes sends this chat's last message again as a new turn; the chat then shows the new "
             "answer in place of the old one.",
    "undo": "Hermes removes this chat's last exchange (the last N with a number); the chat reloads "
            "without it.",
    "title": "Names this chat's Hermes session; Past sessions shows the new title.",
    "discard": "Drops a turn Hermes lost in a restart, so this chat can go on: use the id Hermes's "
               "error names.",
    "goal": "Hermes keeps working toward the goal in turns of its own; reopen the chat to see them.",
    "loop": "Hermes runs the prompt again in turns of its own; reopen the chat to see them.",
    "heartbeat": "Hermes runs the prompt in turns of its own while the chat is idle; reopen the chat "
                 "to see them.",
    "init": "Writes AGENTS.md in this chat's folder (your home folder).",
    "plan": "Writes a plan under .hermes/plans/ in this chat's folder (your home folder), without "
            "carrying it out.",
    "diff": "Shows the git changes in this chat's folder (your home folder).",
    "status": "Hermes's status for this chat; in a new chat, the dashboard's.",
    "usage": "Hermes's usage for this chat; in a new chat, the dashboard's counts.",
    "reasoning": "Sets reasoning effort for this chat (asks first with --global, which sets the "
                 "default for all); in a new chat, shows the current effort.",
    "tools": "Lists the tools Hermes has in this chat.",
    "yolo": "Asks first: YOLO mode lets Hermes run dangerous commands in this chat without approval.",
    "approvals": "Shows when Hermes asks before dangerous commands; changing it asks first.",
    "autoprune": "Shows automatic session pruning; turning it on or off asks first.",
    "debug": "/debug local shows a redacted report here; /debug asks first, as it uploads the report.",
    "fast": "Sets fast mode for this chat (asks first with --global, which sets it for all).",
    "memory": "Reviews the memory writes Hermes holds for approval; turning that review on or off "
              "(approval) asks first, as it is set for every chat.",
    "codex-runtime": "Shows how Hermes runs OpenAI models; changing it asks first, as it is set for every chat.",
    "personality": "Lists Hermes's personalities; picking one asks first, as it is set for every chat.",
}
GATEWAY_LOCAL_NOTES = {
    "skills": "Lists installed skills here; pending, diff, approve, reject and approval go to Hermes "
              "(approval asks first).",
    "stop": "Stops the run in progress in this chat, like its Stop button; never sent to Hermes. Between runs it says nothing is running.",
    "new": "Starts a new chat (/clear too); this one stays under Past sessions.",
    "model": "Sets the global default model (Hermes's own /model would switch this chat only).",
}
# The menu's notes for the commands web chat does itself in place of Hermes
# (WEB_CHAT_COMMANDS) and its /cron, whatever Hermes's export says.
WEB_CHAT_NOTES = {
    "agents": "Lists the chat turns this dashboard runs or has queued, in every chat, and Hermes's running "
              "tasks, with links to open them.",
    "save": "Downloads this chat's session as json, md or html (redact scrubs credentials first).",
    "branch": "Forks this chat into a new session (ACP session/fork), optionally named, and opens it; this one "
              "stays under Past sessions. Not while Hermes is working in this chat.",
    "bg": "Runs the prompt in a new chat of its own and links to it; this chat is left as it is.",
    "sessions": "Lists recent chats with links to open them; /sessions <title or id> opens one, like /resume.",
    "resume": "Opens a past chat by its title, id or /sessions number (view only where Hermes can't continue it).",
    "cron": "Lists cron jobs; pause, resume or run one by name or id, and remove one once you confirm.",
    "approve": "Allows what Hermes waits on in this chat, as its approval card does: the oldest, or all; "
               "session or always stop it asking again (always asks first).",
    "deny": "Denies what Hermes waits on in this chat, as its approval card does: the oldest, or all. "
            "Hermes isn't told a reason.",
    "copy": "Copies Hermes's last reply in this chat (N: the Nth last) to your clipboard.",
    "paste": "Puts the cursor in the chat box to paste (⌘V or Ctrl+V); an image on the clipboard can be "
             "attached with a button.",
    "image": "Opens the file picker to attach an image (or any file) to your next message.",
    "history": "Lists this chat's last exchanges (10, or N), numbered, with their times.",
    "timestamps": "Shows or hides each message's time, in this browser (on, off, status).",
    "config": "Shows Hermes's config.yaml (or one section of it), read-only, with secrets hidden.",
    "btw": "Asks Hermes a side question about this chat, even while it works; it stays out of the chat.",
    "reload-mcp": "Reloads Hermes's MCP servers from config.yaml once you confirm (every chat picks them up).",
    "reload-skills": "Re-scans Hermes's skills folder for skills installed or removed since.",
    "disk-cleanup": "Runs Hermes's disk-cleanup plugin: status, dry-run, track, forget; quick and deep ask first.",
    "restart": "Restarts Hermes's gateway once you confirm; if chats are running, it names them and offers Restart anyway.",
    "update": "Checks for a new Hermes and shows its update plan; updates once you confirm, while no chat is running.",
    "rollback": "Lists Hermes's filesystem checkpoints; with N, restores one once you confirm.",
    "export": "Exports a Hermes profile (config, skills, theme) to an archive to download.",
    "plugins": "Lists Hermes's installed plugins and their status; updates stay in the Hermes CLI.",
}
GUIDANCE_NOTES = {
    "btw": "This Hermes doesn't offer side questions to web chat; it says what to use instead (/branch, /bg).",
}
BUSY_REJECT_NOTE = "Not while Hermes is working in this chat."
BUSY_QUEUE_NOTE = "While Hermes works in this chat, it waits for the turn to end."

# What /steer and /queue do in web chat, in a turn or between turns. A busy
# chat's /steer goes into the running turn (chat.steer_running_turn): Hermes
# reads it after the turn's next tool call. A busy chat's /queue waits in web
# chat's own queue, behind the running turn (Hermes's queue would leave Stop
# cancelling the queued prompt instead of the running one). Between turns
# Hermes runs either as a new message.
PROMPT_COMMAND_NOTES = {
    "steer": (
        "Steers the turn in progress: Hermes reads it after its next tool call, without "
        "stopping. Between turns Hermes runs it as a new message."
    ),
    "queue": (
        "Waits behind the turn in progress and runs when it ends; between turns it runs "
        "right away. /queue list, edit N, rm N, move A B and clear manage this chat's queue."
    ),
}

# Hermes' queue-management verbs of `/queue` (its CLI's _QUEUE_VERBS), and the
# ones that take an item number. Its ACP `/queue` queues any text as a prompt,
# so web chat answers these itself (slash_commands.py) from the chat's own
# queue rather than have the agent run a turn on "list" or "rm 1".
QUEUE_SUBCOMMANDS = ("list", "ls", "show", "clear", "edit", "set", "rm", "remove", "delete", "del", "pop", "move")
QUEUE_NUMBERED_SUBCOMMANDS = ("edit", "set", "rm", "remove", "delete", "del", "pop", "move")

# Forms of a command web chat can't carry out, by the first word of its
# arguments: the forms, the ones among them that take an item number, and
# what to use instead. The catalog lists them (unsupported_subcommands) so the
# menu marks them before they are sent. None now: web chat edits and moves
# queued messages too (round 14).
UNSUPPORTED_SUBCOMMANDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {}


def _subcommand_form(forms: tuple[str, ...], numbered: tuple[str, ...], args: str) -> str:
    """The form among *forms* that `args` is, else "". As Hermes reads
    `/queue`, the first word is that form only when what follows fits it:
    nothing, or for a form that takes an item number, a number first.
    Anything else is a prompt: "/queue clear the build cache" queues that
    text. chat.js unsupportedSubcommand reads it the same way."""
    word, *rest = args.split(maxsplit=1) or [""]
    word = word.lower()
    if word not in forms:
        return ""
    if not rest:
        return word
    first = rest[0].split(maxsplit=1)[0]
    return word if word in numbered and re.fullmatch(r"[0-9]+", first) else ""


def queue_subcommand(args: str) -> str:
    """The queue-management verb `/queue <args>` is (list, rm, ...), else ""
    for a prompt to queue (see _subcommand_form)."""
    return _subcommand_form(QUEUE_SUBCOMMANDS, QUEUE_NUMBERED_SUBCOMMANDS, args)


def unsupported_subcommand(name: str, args: str) -> str:
    """The form of command `name` that `args` is, if web chat can't carry it
    out (UNSUPPORTED_SUBCOMMANDS), else "" (see _subcommand_form)."""
    forms, numbered, _note = UNSUPPORTED_SUBCOMMANDS.get(name, ((), (), ""))
    return _subcommand_form(forms, numbered, args)


class RegistryUnavailable(RuntimeError):
    """The Hermes registry could not be exported; callers use the fallback."""


def _launcher_exec_argv(launcher: Path, text: str) -> list[str]:
    match = re.search(r"^[ \t]*exec[ \t]", text, re.MULTILINE)
    if match is None:
        raise RegistryUnavailable(f"unrecognised Hermes launcher {launcher}: no exec line")
    try:
        return shlex.split(text[match.end():], comments=True)
    except ValueError as exc:
        raise RegistryUnavailable(f"unrecognised Hermes launcher {launcher}: {exc}") from exc


def _registry_export_command() -> list[str]:
    """Build the exporter command from the installed `hermes` launcher.

    Hermes installs ~/.local/bin/hermes as a sh shim that execs a generated
    launcher, which runs its store Python with `-I -c` code that puts the
    hermes-agent checkout on sys.path and imports `hermes_bootstrap` (it selects
    the dependency environment, whose path changes on `hermes update`). Reading
    the interpreter and checkout from the launcher keeps the export on exactly
    that runtime without hard-coding any of those paths.
    """
    launcher = Path(hermes_cli.HERMES_BIN)
    for _ in range(_LAUNCHER_MAX_DEPTH):
        try:
            text = launcher.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RegistryUnavailable(f"cannot read Hermes launcher {launcher}: {exc}") from exc
        shebang = text.partition("\n")[0][2:].split() if text.startswith("#!") else []
        if shebang and Path(shebang[0]).name.startswith("python"):
            # A pip console script: its interpreter already has hermes_cli installed.
            return [shebang[0], str(EXPORT_SCRIPT)]
        argv = _launcher_exec_argv(launcher, text)
        if len(argv) == 2 and argv[1] == "$@" and Path(argv[0]).is_absolute():
            launcher = Path(argv[0])
            continue
        if "-c" in argv[1:]:
            flags_end = argv.index("-c", 1)
            code = argv[flags_end + 1] if flags_end + 1 < len(argv) else ""
            agent_path = _LAUNCHER_AGENT_PATH_RE.search(code)
            if agent_path and _LAUNCHER_BOOTSTRAP_RE.search(code):
                # Same interpreter and flags (-I) as the launcher; the exporter
                # repeats its sys.path insert and `import hermes_bootstrap`.
                return [
                    argv[0],
                    *argv[1:flags_end],
                    str(EXPORT_SCRIPT),
                    "--hermes-agent",
                    agent_path.group("path"),
                ]
        raise RegistryUnavailable(
            f"unrecognised Hermes launcher {launcher}: expected a shim or a hermes_bootstrap runtime"
        )
    raise RegistryUnavailable(f"Hermes launcher chain from {hermes_cli.HERMES_BIN} is too deep")


def _validated_entry(index: int, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"command {index} is not an object")
    for field, expected_type in _REQUIRED_ENTRY_FIELDS.items():
        if not isinstance(item.get(field), expected_type):
            raise ValueError(f"command {index} has invalid {field}")
    if _COMMAND_NAME_RE.fullmatch(item["name"]) is None:
        raise ValueError(f"command {index} has invalid name {item['name'][:80]!r}")
    if not all(isinstance(value, str) for value in item["aliases"] + item["subcommands"]):
        raise ValueError(f"command {index} ({item['name']}) has invalid aliases or subcommands")
    entry = {field: item[field] for field in _REQUIRED_ENTRY_FIELDS}
    entry.update(
        (field, deepcopy(item[field]))
        for field in _OPTIONAL_ENTRY_FIELDS
        if field in item and _valid_optional_field(field, item[field])
    )
    return entry


def _valid_optional_field(field: str, value: Any) -> bool:
    if not isinstance(value, _OPTIONAL_ENTRY_FIELDS[field]):
        return False
    if field in ("verdict", "arg_verdict"):
        return value in _VERDICTS
    if field == "busy_policy":
        return value in _BUSY_POLICIES
    if field in ("desktop_subcommands", "gateway_rpc"):
        return all(isinstance(item, str) for item in value)
    if field == "subcommand_verdicts":
        return all(isinstance(word, str) and verdict in _VERDICTS for word, verdict in value.items())
    return True


def _validate_export(payload: Any) -> list[dict[str, Any]]:
    """The export's valid entries. An invalid one (a plugin's odd name, say) is
    skipped and logged once, so it doesn't cost the rest of Hermes' registry;
    an export with entries but none valid is rejected."""
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("unsupported Hermes command export")
    commands = payload.get("commands")
    if not isinstance(commands, list):
        raise ValueError("Hermes command export has no command list")
    validated: list[dict[str, Any]] = []
    for index, item in enumerate(commands):
        try:
            validated.append(_validated_entry(index, item))
        except ValueError as exc:
            if str(exc) not in _SKIPPED_ENTRIES:
                _SKIPPED_ENTRIES.add(str(exc))
                LOGGER.warning("Skipping a Hermes registry entry: %s", exc)
    if commands and not validated:
        raise ValueError(f"none of its {len(commands)} commands is valid")
    return validated


def _export_registry_commands() -> list[dict[str, Any]]:
    command = _registry_export_command()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=REGISTRY_EXPORT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RegistryUnavailable(
            f"registry export timed out after {REGISTRY_EXPORT_TIMEOUT_SECONDS:g}s"
        ) from exc
    except OSError as exc:
        raise RegistryUnavailable(f"cannot start {command[0]}: {exc}") from exc
    if result.returncode != 0:
        stderr_lines = (result.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else f"exit status {result.returncode}"
        raise RegistryUnavailable(detail[:500])
    try:
        return _validate_export(json.loads(result.stdout))
    except ValueError as exc:
        raise RegistryUnavailable(f"invalid registry export: {exc}") from exc


def _run_export() -> list[dict[str, Any]]:
    """Export the registry; any failure is a RegistryUnavailable, so an
    unexpected error is remembered (and logged) once like the expected ones,
    not retried with a new traceback on every request."""
    try:
        return _export_registry_commands()
    except RegistryUnavailable:
        raise
    except Exception as exc:
        raise RegistryUnavailable(f"registry export failed: {type(exc).__name__}: {exc}") from exc


def _remember_export(commands: list[dict[str, Any]]) -> None:
    global _CACHE, _FAILURE
    _CACHE = (time.monotonic(), deepcopy(commands))
    _FAILURE = None


def _remember_failure(exc: RegistryUnavailable) -> None:
    global _FAILURE
    _FAILURE = (time.monotonic(), str(exc))
    LOGGER.warning(
        "Hermes registry unavailable; using %s for %gs: %s",
        "the last export" if _CACHE else "dashboard fallback",
        REGISTRY_FAILURE_CACHE_SECONDS,
        exc,
    )


def _registry_is_stale(now: float) -> bool:
    """Whether the last export (or failed export) is due to be run again."""
    if _FAILURE is not None:
        return now - _FAILURE[0] >= REGISTRY_FAILURE_CACHE_SECONDS
    return _CACHE is not None and now - _CACHE[0] >= REGISTRY_CACHE_SECONDS


def _refresh_in_background() -> None:
    """Export a stale registry again; requests use the last outcome meanwhile."""
    global _REFRESH
    commands, failure = None, None
    try:
        commands = _run_export()
    except RegistryUnavailable as exc:
        failure = exc
    finally:
        with _LOCK:
            _REFRESH = None
            if failure is not None:
                _remember_failure(failure)
            elif commands is not None:
                _remember_export(commands)


def load_registry_commands(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Load and cache safe registry metadata from Hermes' own runtime.

    Only the first load (or a forced one) waits for the export, which takes
    about 2 s. Later loads return the last outcome at once; once it is stale,
    a background export replaces it (the registry changes only on `hermes
    update`). A failure is logged once and re-raised, or the last good export
    is kept, for REGISTRY_FAILURE_CACHE_SECONDS before Hermes is tried again.

    Raises RegistryUnavailable.
    """
    global _REFRESH
    with _LOCK:
        if force_refresh or (_CACHE is None and _FAILURE is None):
            try:
                commands = _run_export()
            except RegistryUnavailable as exc:
                _remember_failure(exc)
                raise
            _remember_export(commands)
            return deepcopy(commands)
        if _REFRESH is None and _registry_is_stale(time.monotonic()):
            _REFRESH = threading.Thread(
                target=_refresh_in_background, name="hermes-registry-refresh", daemon=True
            )
            _REFRESH.start()
        if _CACHE is not None:
            return deepcopy(_CACHE[1])
        raise RegistryUnavailable(_FAILURE[1])


def registry_refresh_pending() -> bool:
    """Whether the registry is being exported again: what load_registry_commands
    just served was stale (it can be days old after an idle stretch or a
    `hermes update`), and the page rendered with it asks for the fresh one
    (chat.js, GET /chat/commands)."""
    with _LOCK:
        return _REFRESH is not None


def wait_for_registry_refresh(timeout: float = REGISTRY_EXPORT_TIMEOUT_SECONDS) -> None:
    """Wait (at most *timeout* seconds) for a stale registry's export to end."""
    with _LOCK:
        refresh = _REFRESH
    if refresh is not None:
        refresh.join(timeout)


def _safe_aliases(entry: dict[str, Any]) -> list[str]:
    """The entry's aliases that resolve when sent ("/reset"), as the catalog
    lists them: the chat menu sends an alias typed in full as it is."""
    names = (str(value).lstrip("/") for value in entry.get("aliases") or [])
    return list(dict.fromkeys(f"/{alias}" for alias in names if _COMMAND_NAME_RE.fullmatch(alias)))


def gateway_verdicts_known(entries: list[dict[str, Any]]) -> bool:
    """Whether *entries* carry Hermes's gateway verdicts: an export from
    Hermes v0.23 or later, whose ACP is a viewer of its gateway."""
    return any("verdict" in entry for entry in entries)


# /skills on v0.23: the installed list here, its review forms through Hermes.
_GATEWAY_SKILLS_METADATA = (
    "Show installed skills; pending, diff, approve, reject and approval review what Hermes has staged.",
    "[pending|diff|approve|reject|approval]",
    (),
    ("pending", "diff", "approve", "reject", "approval"),
)


def _with_local_metadata(entry: dict[str, Any], gateway: bool = False) -> dict[str, Any]:
    """*entry* with web chat's description, arguments and added aliases for a
    command it answers or shapes itself (_LOCAL_METADATA). With Hermes's
    gateway verdicts (*gateway*), only for those it still answers itself:
    the ones it sends Hermes keep Hermes's metadata."""
    name = str(entry["name"]).lstrip("/")
    if name in WEB_CHAT_COMMANDS and entry.get("source") != "dashboard-fallback":
        # Done here in Hermes's place, as Hermes words them: its registry's
        # entry keeps its own description and aliases, and its arguments
        # unless web chat takes others.
        return {**entry, "args_hint": WEB_ARGS_HINTS[name]} if name in WEB_ARGS_HINTS else entry
    if name not in _LOCAL_METADATA:
        return entry
    if gateway and name not in GATEWAY_LOCAL_COMMANDS | {"queue"}:
        return entry
    description, args_hint, aliases, subcommands = _LOCAL_METADATA[name]
    if gateway and name == "skills":
        description, args_hint, aliases, subcommands = _GATEWAY_SKILLS_METADATA
        subcommands = tuple(entry.get("desktop_subcommands") or subcommands)
    return {
        **entry,
        "description": description,
        "args_hint": args_hint,
        "aliases": [*(entry.get("aliases") or []), *aliases],
        "subcommands": list(subcommands),
    }


def _registry_or_fallback() -> tuple[list[dict[str, Any]], bool]:
    """The registry's entries and True, or the fallback's and False while it
    can't be loaded."""
    try:
        return load_registry_commands(), True
    except RegistryUnavailable:
        return _fallback_registry_commands(), False


def get_command_aliases() -> dict[str, str]:
    """Return the safe aliases the catalog lists, without loading model
    metadata: the registry's, or the fallback's while it can't be loaded."""
    entries, _loaded = _registry_or_fallback()
    gateway = gateway_verdicts_known(entries)
    aliases: dict[str, str] = {}
    for entry in entries:
        entry = _with_local_metadata(entry, gateway)
        canonical = str(entry["name"]).lstrip("/")
        for alias in _safe_aliases(entry):
            aliases.setdefault(alias, f"/{canonical}")
    return aliases


def find_registry_command(name: str) -> dict[str, Any] | None:
    """Return Hermes' registry entry for a command name, or None if it has none.

    Raises RegistryUnavailable when the registry cannot be loaded, so callers
    can tell "Hermes has no such command" from "Hermes' list is unknown".
    """
    wanted = name.lstrip("/")
    return next((entry for entry in load_registry_commands() if entry["name"] == wanted), None)


def _local_category(name: str) -> str:
    """Category for dashboard-authored metadata, matching where the command runs."""
    if name in GUIDANCE_ONLY_COMMANDS:
        return "Guidance"
    if name in DASHBOARD_COMMANDS | CHAT_RUN_COMMANDS or name in LOCAL_ALIAS_COMMANDS:
        return "Dashboard"
    return "ACP"


def _fallback_registry_commands() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": description,
            "category": _local_category(name),
            "aliases": list(aliases),
            "args_hint": args_hint,
            "subcommands": list(subcommands),
            "cli_only": False,
            "gateway_only": False,
            "gateway_available": True,
            "source": "dashboard-fallback",
        }
        for name, description, args_hint, aliases, subcommands in _FALLBACK_COMMANDS
    ]


def _with_supported_metadata(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill the registry's gaps in web chat's own commands without
    duplicating validated entries."""
    combined = deepcopy(entries)
    known = {str(entry.get("name") or "").lstrip("/") for entry in combined}
    for name, description, args_hint, aliases, subcommands in _FALLBACK_COMMANDS:
        if name not in DASHBOARD_COMMANDS or name in known:
            continue
        combined.append(
            {
                "name": name,
                "description": description,
                "category": _local_category(name),
                "aliases": list(aliases),
                "args_hint": args_hint,
                "subcommands": list(subcommands),
                "cli_only": False,
                "gateway_only": False,
                "gateway_available": False,
                "source": "dashboard-metadata",
            }
        )
        known.add(name)
    return combined


def get_command_catalog() -> list[dict[str, Any]]:
    """Return the live command catalog, falling back without breaking the page."""
    entries, _loaded = _registry_or_fallback()
    entries = _with_supported_metadata(entries)
    try:
        from app.services.model import get_model_info

        model_info = get_model_info()
    except Exception as exc:
        LOGGER.warning("Model choices unavailable for command catalog: %s", exc)
        model_info = {"current": {}, "available": []}
    return build_command_catalog(entries, model_info=model_info)


@dataclass(frozen=True)
class CommandPolicy:
    """What web chat does with one slash command (command_policy)."""

    name: str
    # "local" (answered here), "guidance" (what to use instead), "forward"
    # (sent to Hermes), "refused" (not run in web chat), "refused_form"
    # (Hermes doesn't run this form of it), or "unknown".
    action: str
    # Decided from Hermes's gateway verdicts (v0.23+), not web chat's own list.
    gateway: bool = False
    # Refused: why, in place of the surface the registry names ("" for that)...
    reason: str = ""
    # ... or after it: where to go instead.
    hint: str = ""
    # refused_form: the form (first word) Hermes refuses.
    form: str = ""
    # Forward: Hermes's mid-turn policy ("reject": only between turns).
    busy: str = "reject"
    # Hermes answers with a turn: the reply is the agent's Markdown.
    turn: bool = False
    # Asked before it is sent (what it does), "" to send it as typed.
    confirm: str = ""
    # Hermes rewinds the session: the chat reloads its history afterwards.
    reload_history: bool = False
    # Makes no sense in a chat with no Hermes session yet...
    needs_session: bool = False
    # ... or is answered here in one (the dashboard's own view).
    local_in_new_chat: bool = False
    # Unknown: whether Hermes's command list could be read.
    registry_loaded: bool = True


def _offers_rpc(entry: dict[str, Any] | None) -> bool:
    """Whether Hermes's gateway offers an app the call a GATEWAY_RPC_COMMANDS
    command needs (the export's gateway_rpc)."""
    return bool((entry or {}).get("gateway_rpc"))


def _runs_here_anyway(name: str, entry: dict[str, Any] | None) -> bool:
    """Web chat does it whatever Hermes's verdict: a plugin's command it runs
    (PLUGINS_RUN_HERE), or a command whose gateway call this Hermes offers."""
    if entry is not None and entry.get("source") == "plugin":
        return name in PLUGINS_RUN_HERE
    return name in GATEWAY_RPC_COMMANDS and _offers_rpc(entry)


def _legacy_policy(name: str, entry: dict[str, Any] | None, loaded: bool) -> CommandPolicy:
    """Web chat's own list, for a Hermes without gateway verdicts."""
    if _runs_here_anyway(name, entry):
        return CommandPolicy(name, "local")
    if name in GUIDANCE_ONLY_COMMANDS:
        return CommandPolicy(name, "guidance")
    if name in DASHBOARD_COMMANDS or name in LOCAL_ALIAS_COMMANDS:
        return CommandPolicy(name, "local")
    if name in ACP_COMMANDS:
        return CommandPolicy(name, "forward", turn=name in TURN_COMMANDS)
    if entry is None:
        return CommandPolicy(name, "unknown", registry_loaded=loaded)
    return CommandPolicy(name, "refused", hint=REFUSAL_HINTS.get(name, ""))


def _gateway_runs(entry: dict[str, Any]) -> bool:
    """Whether Hermes's gateway runs any form of the command on an ACP
    session: ACP answers it (a route), or slash.exec reads or controls it."""
    if entry.get("acp_route") or entry.get("verdict") in ("read", "control"):
        return True
    return any(verdict != "refused" for verdict in (entry.get("subcommand_verdicts") or {}).values())


def _refused_form(entry: dict[str, Any], args: str) -> str:
    """The first word of *args* when Hermes refuses that form of a command it
    otherwise runs (`/usage reset`, `/kanban create`), else "". ACP answers a
    route whatever its arguments, and a word the export didn't ask Hermes
    about is Hermes's to judge."""
    if entry.get("acp_route"):
        return ""
    word = _first_word(args)
    return word if (entry.get("subcommand_verdicts") or {}).get(word) == "refused" else ""


def _gateway_policy(name: str, args: str, entry: dict[str, Any] | None) -> CommandPolicy:
    """What web chat does with a command on Hermes v0.23's gateway ACP: what
    Hermes runs is sent as typed, except where web chat answers it itself,
    points elsewhere, or keeps it out (GATEWAY_*)."""
    if entry is None:
        return CommandPolicy(name, "unknown", gateway=True)
    if _runs_here_anyway(name, entry):
        return CommandPolicy(name, "local", gateway=True)
    if entry.get("source") == "plugin":
        return CommandPolicy(name, "refused", gateway=True, reason=PLUGIN_REFUSAL)
    if name in GUIDANCE_ONLY_COMMANDS & GATEWAY_RPC_COMMANDS:
        # /btw: why not, and what to use instead.
        return CommandPolicy(name, "guidance", gateway=True)
    if name in GATEWAY_RPC_COMMANDS:
        return CommandPolicy(name, "refused", gateway=True, reason=rpc_refusal(name))
    if name in GATEWAY_REFUSED_COMMANDS:
        return CommandPolicy(name, "refused", gateway=True, reason=GATEWAY_REFUSED_COMMANDS[name])
    forms = entry.get("subcommand_verdicts") or {}
    if name in GATEWAY_LOCAL_COMMANDS and not (
        # /skills' review forms go to Hermes; its list, and the forms Hermes
        # refuses (search, install, ...), are answered here.
        name == "skills" and forms.get(_first_word(args), "refused") != "refused"
    ):
        return CommandPolicy(name, "local", gateway=True)
    if not _gateway_runs(entry):
        return CommandPolicy(name, "refused", gateway=True, hint=REFUSAL_HINTS.get(name, ""))
    form = _refused_form(entry, args)
    if form:
        return CommandPolicy(name, "refused_form", gateway=True, form=form)
    asks, question = CONFIRMS.get(name, (None, ""))
    return CommandPolicy(
        name,
        "forward",
        gateway=True,
        busy=entry.get("busy_policy") or "reject",
        turn=name in TURN_COMMANDS or entry.get("gateway_kind") == "prompt",
        confirm=question if asks is not None and asks(args) else "",
        reload_history=name in RELOADS_HISTORY,
        needs_session=name in NEEDS_SESSION,
        local_in_new_chat=name in LOCAL_IN_NEW_CHAT,
    )


def command_policy(command: str, args: str = "") -> CommandPolicy:
    """What web chat does with `<command> <args>` (a canonical name, as
    parse_slash_command resolves it): from Hermes's gateway verdicts when its
    export has them (v0.23), else from web chat's own list."""
    name = command.lstrip("/").lower()
    entries, loaded = _registry_or_fallback()
    entry = next((item for item in entries if item["name"] == name), None)
    if gateway_verdicts_known(entries):
        policy = _gateway_policy(name, args, entry)
    else:
        policy = _legacy_policy(name, entry, loaded)
    if policy.action == "local" and name in WEB_REFUSED_FORMS and args.strip():
        # `/plugins update`, `/image <path>`: web chat does only the bare form.
        return CommandPolicy(name, "refused_form", gateway=policy.gateway, form=args.split()[0],
                             reason=WEB_REFUSED_FORMS[name])
    return policy


def runnable_commands() -> set[str]:
    """Every command web chat runs, answers or sends on ("/name"), for the
    suggestions an unknown name gets."""
    entries, loaded = _registry_or_fallback()
    gateway = gateway_verdicts_known(entries)
    by_name = {str(entry["name"]): entry for entry in reversed(entries)}
    return {
        f"/{name}"
        for name in set(by_name) | DASHBOARD_COMMANDS | GUIDANCE_ONLY_COMMANDS
        if (
            _gateway_policy(name, "", by_name.get(name))
            if gateway
            else _legacy_policy(name, by_name.get(name), loaded)
        ).action in ("local", "guidance", "forward")
    }


def _forward_note(name: str, policy: CommandPolicy) -> str:
    if name in PROMPT_COMMAND_NOTES:
        return PROMPT_COMMAND_NOTES[name]
    if not policy.gateway:
        return "Sent through the Agentic OS Hermes connection."
    busy = BUSY_REJECT_NOTE if policy.busy == "reject" else BUSY_QUEUE_NOTE
    return f"{FORWARD_NOTES.get(name, 'Sent to Hermes.')} {busy}"


def refusal_note(entry: dict[str, Any], policy: CommandPolicy) -> tuple[str, str]:
    """(availability, note) for a command web chat doesn't run: the surface
    the registry names, or web chat's reason, and where to go instead."""
    if policy.reason:
        return "unsupported", policy.reason
    if entry.get("cli_only"):
        availability, note = "cli_only", "Available only in the Hermes terminal CLI."
    elif entry.get("gateway_only"):
        availability, note = (
            "gateway_only",
            "Available in Discord/gateway sessions; unavailable in Agentic OS web chat.",
        )
    elif policy.gateway:
        availability, note = (
            "unsupported",
            "Hermes's gateway doesn't run it for web chat yet; use it in Discord or the Hermes CLI.",
        )
    else:
        availability, note = (
            "unsupported",
            "Available through Hermes Discord/CLI surfaces; unsupported in Agentic OS web chat.",
        )
    return availability, f"{note} {policy.hint}" if policy.hint else note


def _availability(entry: dict[str, Any], gateway: bool = False) -> tuple[str, bool, str]:
    name = entry["name"]
    policy = _gateway_policy(name, "", entry) if gateway else _legacy_policy(name, entry, True)
    # Sendable: web chat answers these itself (GUIDANCE_MARKDOWN), so the menu
    # must not block them like the commands it can't answer.
    if policy.action == "guidance":
        return "guidance", True, GUIDANCE_NOTES.get(
            name,
            "Web chat replies with what to use here; the command itself runs in Discord or the Hermes CLI.",
        )
    if policy.action == "local":
        note = GATEWAY_LOCAL_NOTES.get(name) if gateway or name == "stop" else None
        return "dashboard", True, note or WEB_CHAT_NOTES.get(name) or "Runs in Agentic OS web chat."
    if policy.action == "forward":
        return "acp", True, _forward_note(name, policy)
    availability, note = refusal_note(entry, policy)
    return availability, False, note


@dataclass(frozen=True)
class SlashCommandChoice:
    value: str
    label: str = ""
    description: str = ""
    is_current: bool = False

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["label"] = self.label or self.value
        return result


@dataclass(frozen=True)
class SlashCommandArg:
    name: str
    kind: str = "text"
    optional: bool = True
    description: str = ""
    default: str = ""
    choices: tuple[SlashCommandChoice, ...] = ()
    allow_custom: bool = False
    repeatable: bool = False
    depends_on: tuple[tuple[str, str], ...] = ()
    # Names of arguments that rule this one out once they have a value.
    excludes: tuple[str, ...] = ()
    # min/max for integers; pattern (a full-match regex valid in Python and
    # JS) plus a message saying what it accepts for other values.
    validation: tuple[tuple[str, int | str], ...] = ()
    value: str = ""
    # Said before a value that isn't one of the choices is sent: the menu then
    # asks for a second Enter or Send (an unlisted /model ID may be a typo).
    unlisted_warning: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "optional": self.optional,
            "description": self.description,
            "default": self.default,
            "choices": [choice.to_dict() for choice in self.choices],
            "allow_custom": self.allow_custom,
            "repeatable": self.repeatable,
            "depends_on": [list(item) for item in self.depends_on],
            "excludes": list(self.excludes),
            "validation": dict(self.validation),
            "value": self.value,
            "unlisted_warning": self.unlisted_warning,
        }


def _choices(values: list[str] | tuple[str, ...], current: str = "") -> tuple[SlashCommandChoice, ...]:
    return tuple(
        SlashCommandChoice(value=value, is_current=value == current) for value in values
    )


def listed_model_ids(info: dict[str, Any]) -> list[str]:
    """The current model, then the recent ones that fit its provider: the IDs
    `/model` offers (get_model_info's *info*)."""
    ids: list[str] = []
    current = str((info.get("current") or {}).get("default") or "")
    for value in [current, *[str(item.get("id") or "") for item in info.get("available") or []]]:
        if value and value not in ids:
            ids.append(value)
    return ids


def _model_choices(info: dict[str, Any]) -> tuple[SlashCommandChoice, ...]:
    current = str((info.get("current") or {}).get("default") or "")
    return _choices(listed_model_ids(info), current)


def model_command_choices(info: dict[str, Any]) -> list[dict[str, Any]]:
    """The model IDs `/model` offers for get_model_info's *info*, as the
    catalog lists them. The Model card carries them each time it renders
    (partials/model.html), so the chat menu, rendered with the page, keeps up
    with a model change."""
    return [choice.to_dict() for choice in _model_choices(info)]


def _model_arguments(context: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Web chat accepts `/model`, `/model <id> [--global]` and `/model --refresh`.
    # `/model <id>` always writes model.default; --global is kept for CLI habit.
    info = context.get("model_info") or {}
    return (
        SlashCommandArg(
            "model",
            kind="choice",
            description="Current, recent, or custom model ID.",
            choices=_model_choices(info),
            allow_custom=True,
            excludes=("refresh",),
            unlisted_warning=(
                "Not a current or recently used model. Check the ID: it becomes the default "
                "for new chats, Discord, cron and the CLI."
            ),
        ),
        SlashCommandArg(
            "global",
            kind="flag",
            value="--global",
            description="No extra effect in web chat: the model is always set globally.",
            depends_on=(("model", "*"),),
        ),
        SlashCommandArg(
            "refresh",
            kind="flag",
            value="--refresh",
            description="Refresh model data.",
            excludes=("model",),
        ),
    )


def _insights_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return (
        SlashCommandArg(
            "days",
            kind="integer",
            optional=True,
            description="Positive number of days to include.",
            default="30",
            choices=_choices(("7", "14", "30", "90")),
            allow_custom=True,
            validation=(("min", 1), ("max", 3650)),
        ),
        SlashCommandArg(
            "source",
            kind="flag",
            optional=True,
            description="Limit insights to a session source.",
            # Common session sources; `/insights` accepts any safe source slug.
            choices=_choices(
                ("cli", "discord", "cron", "telegram", "slack", "whatsapp", "signal", "imessage", "acp", "subagent")
            ),
            allow_custom=True,
            validation=(
                ("pattern", INSIGHTS_SOURCE_PATTERN),
                (
                    "message",
                    "Use up to 32 letters, numbers, underscores or hyphens, starting with a letter or number.",
                ),
            ),
            value="--source",
        ),
    )


def _entry_subcommands(context: dict[str, Any], fallback: tuple[str, ...]) -> tuple[str, ...]:
    values = tuple(str(value) for value in (context.get("entry") or {}).get("subcommands") or ())
    return values or fallback


def commands_page_count(total: int) -> int:
    """Number of `/commands` pages for a catalog of *total* commands."""
    return max(1, -(-total // COMMANDS_PAGE_SIZE))


def _commands_arguments(context: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    pages = commands_page_count(context["command_count"])
    return (
        SlashCommandArg(
            "page",
            kind="integer",
            optional=True,
            default="1",
            choices=_choices(tuple(str(page) for page in range(1, pages + 1))),
            validation=(("min", 1), ("max", pages)),
        ),
    )


def _fixed_choice_arguments(fallback: tuple[str, ...], *, global_flag: bool = False):
    def factory(context: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
        # A command web chat answers itself takes none (/reasoning without
        # Hermes's gateway verdicts is read-only here).
        if not str((context.get("entry") or {}).get("args_hint") or "").strip():
            return ()
        # Hermes lists --global among the subcommands of /fast and
        # /reasoning: it is the flag below, not a value too.
        values = tuple(value for value in _entry_subcommands(context, fallback) if not value.startswith("-"))
        args = [SlashCommandArg("value", kind="choice", choices=_choices(values))]
        if global_flag:
            args.append(SlashCommandArg("global", kind="flag", value="--global"))
        return tuple(args)

    return factory


def _subcommand_arguments(fallback: tuple[str, ...]):
    def factory(context: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
        return (
            SlashCommandArg(
                "subcommand",
                kind="choice",
                optional=True,
                choices=_choices(_entry_subcommands(context, fallback)),
            ),
            SlashCommandArg(
                "arguments",
                kind="remainder",
                optional=True,
                allow_custom=True,
                repeatable=True,
                depends_on=(("subcommand", "*"),),
            ),
        )

    return factory


def _text_arguments(name: str, *, remainder: bool = False):
    def factory(context: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
        # Optional when Hermes' hint is bracketed, e.g. /title's "[name]".
        args_hint = str((context.get("entry") or {}).get("args_hint") or "")
        return (
            SlashCommandArg(
                name,
                kind="remainder" if remainder else "text",
                optional=args_hint.lstrip().startswith("["),
                allow_custom=True,
            ),
        )

    return factory


def _platform_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return (
        SlashCommandArg(
            "action", kind="choice", optional=False, choices=_choices(("pause", "resume", "list"))
        ),
        SlashCommandArg(
            "name",
            kind="text",
            optional=True,
            allow_custom=True,
            depends_on=(("action", "pause"), ("action", "resume")),
        ),
    )


def _cron_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Web chat's `/cron [list]` and `/cron pause|resume|run|remove <job>`
    # (slash_commands.py): only a job's action takes the job.
    actions = ("pause", "resume", "run", "remove")
    return (
        SlashCommandArg("subcommand", kind="choice", optional=True, choices=_choices(("list", *actions))),
        SlashCommandArg("job", kind="text", optional=False, allow_custom=True,
                        description="A job's id or name, as /cron list shows them.",
                        depends_on=tuple(("subcommand", action) for action in actions)),
    )


def _save_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Hermes's `/save <json|md|html> [filename] [redact]` (web_chat_commands.py).
    return (
        # Hermes also takes "markdown" and "snapshot" (web_chat_commands.SAVE_FORMATS).
        SlashCommandArg("format", kind="choice", optional=False, choices=_choices(("md", "json", "html")),
                        allow_custom=True),
        SlashCommandArg("filename", kind="text", optional=True, allow_custom=True,
                        description="The download's file name."),
        SlashCommandArg("redact", kind="flag", value="redact",
                        description="Replace the keys, tokens and passwords it recognises first."),
    )


def _branch_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Hermes's `/branch [--here] [name]`: --here has no extra effect in web
    # chat, which always opens the branch here.
    return (
        SlashCommandArg("here", kind="flag", value="--here",
                        description="No extra effect in web chat: the branch opens here."),
        SlashCommandArg("name", kind="remainder", optional=True, allow_custom=True,
                        description="A title for the branch."),
    )


def _no_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return ()


def _number_arguments(name: str, description: str, *, default: str = ""):
    def factory(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
        return (
            SlashCommandArg(name, kind="integer", optional=True, description=description, default=default,
                            allow_custom=True, validation=(("min", 1),)),
        )

    return factory


def _approve_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Web chat's `/approve [all] [session|always]` (web_chat_commands.py).
    return (
        SlashCommandArg("all", kind="flag", value="all",
                        description="Every approval this chat waits on, not only the oldest."),
        SlashCommandArg("scope", kind="choice", optional=True, choices=(
            SlashCommandChoice("session", description="Don't ask again for commands like it in this session."),
            SlashCommandChoice("always", description="Add it to Hermes's permanent allowlist (asks first)."),
        )),
    )


def _deny_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return (
        SlashCommandArg("all", kind="flag", value="all",
                        description="Every approval this chat waits on, not only the oldest."),
        SlashCommandArg("reason", kind="remainder", optional=True, allow_custom=True,
                        description="Kept here: web chat's connection can't pass a reason on to Hermes."),
    )


def _rollback_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return (
        SlashCommandArg("N", kind="integer", optional=True, allow_custom=True, validation=(("min", 1),),
                        description="The checkpoint to restore, as the list numbers them."),
        SlashCommandArg("all", kind="flag", value="--all", depends_on=(("N", "*"),),
                        description="Restore over your own edits since, too."),
    )


def _compress_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    return (
        SlashCommandArg("arguments", kind="remainder", optional=True, allow_custom=True),
        SlashCommandArg("preview", kind="flag", value="--preview"),
        SlashCommandArg("dry-run", kind="flag", value="--dry-run"),
    )


def _diff_arguments(_: dict[str, Any]) -> tuple[SlashCommandArg, ...]:
    # Hermes reads /diff's words as a set: a scope (staged, all, session),
    # --stat, and paths, in any order (gateway/slash_commands.py). Its hint
    # "[staged|all|session] [--stat] [path...]" read as fixed slots made the
    # menu call --stat an unknown option.
    return (
        SlashCommandArg(
            "arguments", kind="remainder", optional=True, allow_custom=True,
            description="staged, all or session; --stat; paths",
        ),
        SlashCommandArg("stat", kind="flag", value="--stat"),
    )


# Typed arguments richer than an args hint can express. Commands web chat runs
# locally otherwise get theirs from _LOCAL_METADATA via _fallback_arguments.
COMMAND_ARGUMENT_OVERRIDES = {
    "model": _model_arguments,
    "insights": _insights_arguments,
    "commands": _commands_arguments,
    "voice": _fixed_choice_arguments(("on", "off", "tts", "status")),
    "footer": _fixed_choice_arguments(("on", "off", "status")),
    "fast": _fixed_choice_arguments(("normal", "fast", "auto", "cold", "ultrafast", "status"), global_flag=True),
    "reasoning": _fixed_choice_arguments(
        ("none", "minimal", "low", "medium", "high", "xhigh", "max", "show", "hide"), global_flag=True
    ),
    "codex-runtime": _fixed_choice_arguments(("auto", "codex_app_server")),
    "curator": _subcommand_arguments(("status", "run", "pause", "resume", "pin", "unpin", "restore", "list-archived")),
    "suggestions": _subcommand_arguments(("accept", "dismiss", "catalog", "clear")),
    "memory": _subcommand_arguments(("pending", "approve", "reject", "approval")),
    "kanban": _subcommand_arguments(("init", "boards", "create", "list", "show", "assign", "complete")),
    "platform": _platform_arguments,
    # Hermes takes the rest of the line as the title (gateway_chat_commands._title).
    "title": _text_arguments("name", remainder=True),
    "diff": _diff_arguments,
    "queue": _text_arguments("prompt", remainder=True),
    "steer": _text_arguments("prompt", remainder=True),
    "bg": _text_arguments("prompt", remainder=True),
    "btw": _text_arguments("question", remainder=True),
    "save": _save_arguments,
    "branch": _branch_arguments,
    "cron": _cron_arguments,
    "resume": _text_arguments("name or id", remainder=True),
    "learn": _text_arguments("what to learn from", remainder=True),
    "goal": _text_arguments("subcommand or text", remainder=True),
    "compress": _compress_arguments,
    # Web chat's own versions, and the Hermes-side commands (WEB_ARGS_HINTS).
    "approve": _approve_arguments,
    "deny": _deny_arguments,
    "copy": _number_arguments("N", "Which reply: 1 is the last, 2 the one before it.", default="1"),
    "paste": _no_arguments,
    "image": _no_arguments,
    "history": _number_arguments("N", "How many exchanges to list.", default="10"),
    "timestamps": _fixed_choice_arguments(("on", "off", "status")),
    "config": _text_arguments("section"),
    "plugins": _no_arguments,
    "restart": _no_arguments,
    "update": _no_arguments,
    "reload-mcp": _no_arguments,
    "reload-skills": _no_arguments,
    "rollback": _rollback_arguments,
    "export": _text_arguments("profile"),
    "disk-cleanup": _subcommand_arguments(("status", "dry-run", "quick", "deep", "track", "forget", "help")),
}


def _fallback_arguments(args_hint: str, subcommands: list[str]) -> list[dict[str, Any]]:
    if not args_hint:
        return []
    if subcommands:
        arguments = [
            SlashCommandArg(
                "subcommand",
                kind="choice",
                optional=args_hint.lstrip().startswith("["),
                description="Choose a subcommand.",
                choices=_choices(subcommands),
            ).to_dict()
        ]
        first_hint = re.match(r"\s*(?:\[[^\]]+\]|<[^>]+>)\s*(.*)\Z", args_hint)
        if first_hint and first_hint.group(1):
            arguments.extend(_fallback_arguments(first_hint.group(1), []))
        return arguments

    match = re.fullmatch(r"([<\[])([^>\]]+)([>\]])", args_hint)
    if match:
        opener, inner, _closer = match.groups()
        optional = opener == "["
        repeatable = inner.endswith("...")
        name = inner[:-3] if repeatable else inner
        lowered = name.lower()
        if name.startswith("--"):
            argument = SlashCommandArg(
                name=name[2:], kind="flag", optional=True, value=name
            )
        elif repeatable:
            argument = SlashCommandArg(
                name=name or "arguments",
                kind="remainder",
                optional=optional,
                allow_custom=True,
                repeatable=True,
            )
        elif "|" in name and " " not in name:
            argument = SlashCommandArg(
                name="choice",
                kind="choice",
                optional=optional,
                choices=_choices(tuple(part for part in name.split("|") if part)),
            )
        elif lowered in {"days", "n", "number", "page"}:
            argument = SlashCommandArg(
                name=name,
                kind="integer",
                optional=optional,
                allow_custom=True,
                validation=(("min", 1),),
            )
        elif "path" in lowered or lowered in {"file", "filename"}:
            argument = SlashCommandArg(
                name=name, kind="path", optional=optional, allow_custom=True
            )
        else:
            # Free text (/moa <prompt>, /plan [task], /review [review
            # instructions]): Hermes reads the rest of the line, so a second
            # word is part of it, never "too many arguments".
            argument = SlashCommandArg(
                name=name, kind="remainder", optional=optional, allow_custom=True
            )
        return [argument.to_dict()]

    return [
        SlashCommandArg(
            "arguments",
            kind="remainder",
            optional=not args_hint.lstrip().startswith("<"),
            description=f"Arguments matching: {args_hint}",
            allow_custom=True,
            repeatable="..." in args_hint,
        ).to_dict()
    ]


def build_command_catalog(
    entries: list[dict[str, Any]], model_info: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Build JSON-safe command records from validated registry entries.

    Every Hermes command is listed, the ones web chat can't run (CLI-only ones
    too) as unavailable, so the menu agrees with the send's "Hermes recognises".
    """
    gateway = gateway_verdicts_known(entries)
    selected: list[tuple[str, dict[str, Any]]] = []
    seen_names: set[str] = set()
    for entry in entries:
        name = str(entry["name"]).lstrip("/")
        if name in seen_names or name in LOCAL_ALIAS_COMMANDS:
            continue
        seen_names.add(name)
        selected.append((name, _with_local_metadata(entry, gateway)))

    context = {"model_info": model_info or {}, "command_count": len(selected)}
    catalog: list[dict[str, Any]] = []
    for name, entry in selected:
        args_hint = str(entry.get("args_hint") or "").strip()
        availability, executable, note = _availability({**entry, "name": name}, gateway)
        unsupported_subcommands, numbered_subcommands, unsupported_note = UNSUPPORTED_SUBCOMMANDS.get(
            name, ((), (), "")
        )
        command = f"/{name}"
        override = COMMAND_ARGUMENT_OVERRIDES.get(name)
        arguments = (
            [argument.to_dict() for argument in override({**context, "entry": entry})]
            if override
            else _fallback_arguments(args_hint, list(entry.get("subcommands") or []))
        )
        catalog.append(
            {
                "command": command,
                "name": name,
                "description": str(entry.get("description") or ""),
                "category": str(entry.get("category") or "Other"),
                "aliases": _safe_aliases(entry),
                "args_hint": args_hint,
                "signature": f"{command} {args_hint}".rstrip(),
                "arguments": arguments,
                "shell_quoting": name in SHELL_QUOTING_COMMANDS,
                "interrupts": name in INTERRUPT_COMMANDS,
                "availability": availability,
                "executable": executable,
                "availability_note": note,
                "unsupported_subcommands": list(unsupported_subcommands),
                "unsupported_numbered_subcommands": list(numbered_subcommands),
                "unsupported_subcommand_note": unsupported_note,
                "cli_only": bool(entry.get("cli_only")),
                "gateway_only": bool(entry.get("gateway_only")),
                "gateway_available": bool(entry.get("gateway_available")),
                "source": str(entry.get("source") or "core"),
            }
        )
    return catalog
