"""Dashboard-local slash command handling for the Hermes OS chat.

The web dashboard talks to Hermes through ACP. Hermes v0.23's ACP is a viewer
of its gateway, which runs most registry commands for the session (or refuses
them by name); command_policy says, from Hermes's own verdicts, which ones web
chat sends on, which it answers here and which it keeps out. Text like
`/model` is answered here, before anything reaches Hermes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import re
import secrets
import shlex
import threading
import time

from app import agent_context, settings
from app.deps import plural
from app.services.chat_files import message_label
from app.errors import section_error_message
from app.services.hermes_command_catalog import (
    ACP_COMMANDS,
    COMMANDS_PAGE_SIZE,
    HERMES_SIDE_COMMANDS,
    INSIGHTS_SOURCE_PATTERN,
    WEB_VERSION_COMMANDS,
    CommandPolicy,
    RegistryUnavailable,
    command_policy,
    commands_page_count,
    find_registry_command,
    get_command_aliases,
    get_command_catalog,
    listed_model_ids,
    queue_subcommand,
    runnable_commands,
    unsupported_subcommand,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlashCommandDef:
    command: str
    description: str
    args: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlashCommandResult:
    command: str
    markdown: str
    reset_session: bool = False
    # Re-render the Model card; it shows "saved" only when model_saved (a write
    # happened), not for a read-only `/model --refresh`.
    refresh_model: bool = False
    model_saved: bool = False
    # `/queue list|edit N|rm N|move A B|clear` (verb, the rest): answered from
    # the chat's own queue, which only the event loop reads (run_queue_command).
    queue_action: tuple[str, str] | None = None
    # (command, args) of a command web chat does in Hermes's place on the
    # event loop, with the chat's runs and session at hand
    # (web_chat_commands.run_web_chat_command): /agents, /save, /branch, ...
    chat_action: tuple[str, str] | None = None
    # Asked before it is done (/cron remove): the answer's button sends the
    # command again with this token (confirmation_token).
    confirm_token: str = ""


COMMAND_DEFINITIONS: tuple[SlashCommandDef, ...] = (
    SlashCommandDef("/help", "Show dashboard slash-command help."),
    SlashCommandDef("/commands", "List supported dashboard slash commands.", aliases=("/cmds",)),
    SlashCommandDef("/status", "Show dashboard/Hermes status."),
    SlashCommandDef("/usage", "Show conversation/session usage counts."),
    SlashCommandDef("/insights", "Show read-only Hermes usage insights.", "[days] [--source SOURCE]"),
    SlashCommandDef("/model", "Show or set the global default model.", "[model-id]"),
    SlashCommandDef(
        "/reasoning",
        "Show reasoning effort. Changing effort is intentionally left to the dropdown.",
        "[level]",
    ),
    SlashCommandDef(
        "/cron", "Show scheduled cron jobs; pause, resume, run or remove one.",
        "[list|pause|resume|run|remove] [job]",
    ),
    SlashCommandDef("/skills", "Show installed skill count and examples."),
    SlashCommandDef("/tools", "Explain tool management from the dashboard."),
    # Hermes's /clear resets the session in place, like its /new: here it is /new.
    SlashCommandDef("/new", "Clear the current dashboard chat session id.", aliases=("/reset", "/clear")),
    SlashCommandDef("/stop", "Stop the turn running in this chat."),
    SlashCommandDef("/retry", "Explain retry support for dashboard chat."),
    SlashCommandDef("/undo", "Explain undo support for dashboard chat."),
    # Done here in Hermes's place (web_chat_commands.py): Hermes v0.23 refuses
    # them for an app attached to a session.
    SlashCommandDef("/agents", "Show active agents and running tasks", aliases=("/tasks",)),
    SlashCommandDef("/save", "Export the current conversation", "<json|md|html> [filename] [redact]"),
    SlashCommandDef("/branch", "Branch the current session", "[--here] [name]", aliases=("/fork",)),
    SlashCommandDef("/bg", "Run a prompt in a separate background session", "<prompt>"),
    SlashCommandDef("/btw", "Ask a side question about the current conversation without interrupting it",
                    "<question>"),
    SlashCommandDef("/sessions", "Browse and resume previous sessions"),
    SlashCommandDef("/resume", "Resume a previously-named session", "[name]"),
    # Web chat's own versions of Hermes commands (hermes_command_catalog
    # WEB_VERSION_COMMANDS), and the ones done through Hermes's runtime
    # (HERMES_SIDE_COMMANDS: hermes_side_commands.py).
    SlashCommandDef("/approve", "Approve a pending dangerous command", "[all] [session|always]"),
    SlashCommandDef("/deny", "Deny a pending dangerous command (optionally with a reason)", "[all] [reason]"),
    SlashCommandDef("/copy", "Copy the last assistant response to clipboard", "[N]"),
    SlashCommandDef("/paste", "Attach clipboard image from your clipboard"),
    SlashCommandDef("/image", "Attach a local image file for your next prompt"),
    SlashCommandDef("/history", "Show conversation history", "[N]"),
    SlashCommandDef("/timestamps", "Toggle [HH:MM] timestamps on messages and /history", "[on|off|status]",
                    aliases=("/ts",)),
    SlashCommandDef("/config", "Show current configuration", "[section]"),
    SlashCommandDef("/reload-mcp", "Reload MCP servers from config", aliases=("/reload_mcp",)),
    SlashCommandDef("/reload-skills", "Re-scan ~/.hermes/skills/ for newly installed or removed skills",
                    aliases=("/reload_skills",)),
    SlashCommandDef("/disk-cleanup", "Run Hermes's disk-cleanup plugin",
                    "[status|dry-run|quick|deep|track|forget|help]"),
    SlashCommandDef("/plugins", "List installed plugins and their status"),
    SlashCommandDef("/restart", "Gracefully restart the gateway after draining active runs"),
    SlashCommandDef("/update", "Update Hermes Agent to the latest version"),
    SlashCommandDef("/rollback", "List or restore filesystem checkpoints", "[N] [--all]"),
    SlashCommandDef("/export", "Export a profile (config, skills, theme) to a shareable archive", "[profile]"),
    SlashCommandDef("/profile", "Show active profile info."),
    SlashCommandDef("/debug", "Show debug-report guidance."),
)

COMMANDS: dict[str, SlashCommandDef] = {item.command: item for item in COMMAND_DEFINITIONS}
ALIASES: dict[str, str] = {
    alias: item.command for item in COMMAND_DEFINITIONS for alias in item.aliases
}
# The commands web chat sends a Hermes without gateway verdicts (v0.22's
# in-process ACP). From v0.23, command_policy decides from Hermes's own.
ACP_PASSTHROUGH_COMMANDS = frozenset(
    f"/{name}" for name in ACP_COMMANDS if f"/{name}" not in COMMANDS
)
# Hermes runs these commands' text as a prompt between turns (see
# PROMPT_COMMAND_NOTES), so the agent's Markdown answer comes back. In a busy
# chat, routers/chat.py sends a /steer into the running turn and queues a
# /queue prompt behind it.
ACP_PROMPT_COMMANDS = frozenset({"/queue", "/steer"})
# Done by web chat in Hermes's place, on the event loop: they read the chat's
# runs and session, start or fork chats, answer its approval cards, or hand
# the browser something to do (web_chat_commands.py); and the ones done
# through Hermes's own runtime (hermes_side_commands.py). Never sent to Hermes
# as a prompt.
CHAT_ACTION_COMMANDS = frozenset(
    {"/agents", "/save", "/branch", "/bg", "/sessions", "/resume"}
    | {f"/{name}" for name in WEB_VERSION_COMMANDS | HERMES_SIDE_COMMANDS}
)


def split_slash_command(text: str) -> tuple[str, str] | None:
    """Return (lowercased command token, args) if *text* is shaped like a command.

    `//...` and path-like leading slash strings such as `/tmp/foo` are left for
    the normal chat path so users can paste shell comments, URLs, and paths
    without the dashboard stealing them as commands. The command ends at any
    whitespace (a tab or a no-break space too), as in the autocomplete.
    """
    stripped = (text or "").strip()
    if not stripped.startswith("/") or stripped.startswith("//"):
        return None
    first, *rest = stripped.split(maxsplit=1)
    if "/" in first[1:]:
        return None
    return first.lower(), rest[0] if rest else ""


def parse_slash_command(text: str) -> tuple[str, str] | None:
    """Return (canonical_command, args) for a leading dashboard command.

    Only exact command names and registered aliases resolve. Prefixes are never
    expanded: `/m foo` must not become `/model foo`, which writes the global
    Hermes config, and `/n` must not become `/new`. Unknown names fall through
    unchanged so the caller can answer with "Unknown slash command".
    """
    split = split_slash_command(text)
    if split is None:
        return None
    raw_command, args = split
    static_command = ALIASES.get(raw_command)
    if static_command is not None:
        return static_command, args
    if raw_command in COMMANDS:
        return raw_command, args
    return get_command_aliases().get(raw_command, raw_command), args


def _normalize_markdown_text(value: object) -> str:
    return " ".join(str(value).split())


def _escape_markdown(value: object) -> str:
    return re.sub(
        r"([\\`*_{}\[\]()<>#+\-|])",
        r"\\\1",
        _normalize_markdown_text(value),
    )


def _markdown_code(value: object) -> str:
    text = _normalize_markdown_text(value)
    longest_run = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(1, longest_run + 1)
    padding = " " if longest_run else ""
    return f"{fence}{padding}{text}{padding}{fence}"


# `/commands` lists what runs in web chat first, then what it answers with
# guidance, then the rest in Hermes' order (which starts with gateway- and
# CLI-only commands: /start, /topic, /clear).
_LISTING_ORDER = {"dashboard": 0, "acp": 0, "guidance": 1}


def _commands_markdown(args: str = "") -> str:
    try:
        catalog = get_command_catalog()
    except Exception as exc:
        logger.warning("Hermes command catalog rendering failed: %s", type(exc).__name__)
        return "\n".join(
            [
                "## Command catalog unavailable",
                "",
                "Hermes command metadata could not be loaded safely. Please try `/commands` again.",
            ]
        )
    raw_page = args.strip()
    page = 1
    page_is_valid = not raw_page
    if raw_page and len(raw_page) <= 10 and re.fullmatch(r"[1-9][0-9]*", raw_page):
        try:
            page = int(raw_page)
        except (ValueError, OverflowError):
            pass
        else:
            page_is_valid = True
    total = len(catalog)
    total_pages = commands_page_count(total)
    if not page_is_valid or page > total_pages:
        return "\n".join(
            [
                "## Invalid `/commands` page",
                "",
                f"Page must be a positive integer in the available range **1–{total_pages}**.",
                "Try `/commands 1`.",
            ]
        )
    start = (page - 1) * COMMANDS_PAGE_SIZE
    listing = sorted(catalog, key=lambda item: _LISTING_ORDER.get(item.get("availability"), 2))
    page_items = listing[start : start + COMMANDS_PAGE_SIZE]
    groups: dict[str, list[dict]] = {}
    for item in page_items:
        groups.setdefault(str(item.get("category") or "Other"), []).append(item)

    lines = [
        "## Hermes slash commands",
        "",
        f"Page **{page}/{total_pages}** · Showing **{len(page_items)}** of **{total}** commands, "
        "the ones that run in web chat first",
        "",
    ]
    for category, items in groups.items():
        lines.extend([f"### {_escape_markdown(category)}", ""])
        for item in items:
            signature = item.get("signature") or item.get("command") or ""
            aliases = item.get("aliases") or []
            alias_text = (
                f" _(aliases: {', '.join(_markdown_code(alias) for alias in aliases)})_"
                if aliases
                else ""
            )
            availability_key = _normalize_markdown_text(item.get("availability") or "unknown")
            availability = {
                "dashboard": "Dashboard",
                "acp": "ACP",
                "guidance": "Guidance",
                "gateway_only": "Gateway only",
                "cli_only": "CLI only",
                "unsupported": "Unsupported",
            }.get(availability_key, availability_key.replace("_", " ").capitalize())
            note = _escape_markdown(item.get("availability_note") or "")
            description = _escape_markdown(item.get("description") or "")
            lines.append(f"- {_markdown_code(signature)}{alias_text} — {description}")
            lines.append(f"  - **Availability:** {_escape_markdown(availability)} — {note}")
        lines.append("")
    if page < total_pages:
        lines.append(f"Page **{page}/{total_pages}** — next: `/commands {page + 1}`")
    elif total_pages > 1:
        lines.append(f"Page **{page}/{total_pages}** — the last page")
    return "\n".join(lines).rstrip()


def _sessions_count(count: int) -> str:
    return f"{count} {plural(count, 'session')}"


def _current_model_markdown(info: dict) -> str:
    current = info["current"]
    lines = [
        "## Current model",
        "",
        f"- **Model:** `{current.get('default', 'unknown')}` ({current.get('display_name', 'unknown')})",
        f"- **Provider:** `{current.get('provider', '')}` ({current.get('provider_display', '')})",
        f"- **API mode:** `{current.get('api_mode', '')}`",
    ]
    if info.get("current_mismatch"):
        lines.extend([
            "",
            f"**Warning:** this model doesn't match the configured provider. {info['current_mismatch']} "
            "Run `hermes model` in the Hermes CLI to fix it.",
        ])
    available = info.get("available") or []
    if available:
        provider = current.get("provider_display")
        lines.extend(["", f"### Recently used models ({provider})" if provider else "### Recently used models"])
        for item in available[:8]:
            lines.append(
                f"- `{item['id']}` — {_sessions_count(item['sessions'])}, last used {item['last_used']}"
            )
    other = info.get("other_providers") or []
    if other:
        lines.extend(["", "### Models for other providers"])
        # Like the Model card, each says why it doesn't fit the configured
        # provider, not which providers ran it: those can include that one.
        for item in other[:8]:
            lines.append(
                f"- `{item['id']}` — {_escape_markdown(item['mismatch'])}; "
                f"{_sessions_count(item['sessions'])}, last used {item['last_used']}"
            )
    lines.extend([
        "",
        "Use `/model <model-id>` or the model dropdown above to set the global default model within "
        "the configured provider. To change provider, run `hermes model` in the Hermes CLI.",
    ])
    return "\n".join(lines)


def _model_markdown(args: str) -> tuple[str, bool, bool]:
    """Return (markdown, refresh the Model card, the model was saved)."""
    from app.services.model import ModelProviderMismatch, get_model_info, set_model

    REJECT_HELP = (
        "## Model request rejected\n\n"
        "Valid forms:\n"
        "- `/model` — show current model info.\n"
        "- `/model <model-id>` — set the global default model.\n"
        "- `/model --refresh` — re-read model data from config.\n"
        "- `/model <model-id> --global` — the same; `--global` has no extra effect in web chat.\n\n"
        "Session-only model changes (`--session`) are not supported in web chat. "
        "Trailing text, unknown flags, and combined flags are rejected. "
        "No settings were changed."
    )

    tokens = args.split()
    if not tokens:
        return _current_model_markdown(get_model_info()), False, False

    if "--session" in tokens:
        return REJECT_HELP, False, False

    # Grammar: [model_id] [--global]
    # model_id alone → set persistent
    # model_id --global → set persistent (same)
    # --refresh alone → read-only refresh
    # Flags must come after the model id; positional --global before model_id is rejected.
    non_flag = [t for t in tokens if not t.startswith("-")]
    flags = [t for t in tokens if t.startswith("-")]
    allowed_flags = {"--refresh", "--global"}

    # Token order: all non-flag tokens must precede any flag token
    for idx, t in enumerate(tokens):
        if t.startswith("-") and any(not tok.startswith("-") for tok in tokens[idx:]):
            return REJECT_HELP, False, False

    unknown = [f for f in flags if f not in allowed_flags]
    if unknown:
        return REJECT_HELP, False, False
    if len(flags) != len(set(flags)):
        return REJECT_HELP, False, False
    if len(non_flag) > 1:
        return REJECT_HELP, False, False
    if non_flag and flags and set(flags) != {"--global"}:
        return REJECT_HELP, False, False
    if not non_flag and flags == ["--global"]:
        return REJECT_HELP, False, False

    if not non_flag and flags == ["--refresh"]:
        from app.config import load_config_yaml

        load_config_yaml.cache_clear()
        get_model_info.cache_clear()
        return _current_model_markdown(get_model_info()), True, False

    model_id = non_flag[0] if non_flag else ""
    if not model_id:
        return REJECT_HELP, False, False
    # Reject option-looking model IDs (leading dash or shell quotes) before
    # set_model's own MODEL_ID_RE validation so subprocess writes are never
    # attempted for values that can't be valid model identifiers.
    from app.services.model import MODEL_ID_RE

    if not MODEL_ID_RE.match(model_id.strip()):
        return REJECT_HELP, False, False

    # The chat menu asks before sending an ID it doesn't list; with the menu
    # closed (or from another client) the reply still says so.
    listed = model_id in listed_model_ids(get_model_info())
    try:
        set_model(model_id)
    except ModelProviderMismatch as exc:
        return (
            f"## Model not changed\n\n`{model_id}` doesn't fit the configured provider. {exc}",
            False,
            False,
        )
    except Exception as exc:
        logger.exception("/model couldn't set the model to %s", model_id)
        return (
            "\n".join([
                "## Model switch failed",
                "",
                f"Could not set model to `{model_id}`:",
                "",
                _escape_markdown(section_error_message(exc)),
            ]),
            False,
            False,
        )
    info = get_model_info()["current"]
    lines = [
        "## Model updated",
        "",
        f"- **Model:** `{info.get('default', model_id)}` ({info.get('display_name', model_id)})",
        f"- **Provider:** `{info.get('provider', '')}` ({info.get('provider_display', '')})",
        "",
        "This sets the global default model (`model.default` in config.yaml) used by new chats, "
        "Discord, cron jobs and the CLI.",
    ]
    if not listed:
        lines.extend([
            "",
            f"**Note:** `{model_id}` wasn't the current or a recently used model. If the ID is a typo, "
            "set the right one with `/model <model-id>` or the model dropdown above.",
        ])
    return "\n".join(lines), True, True


def _safe_stats() -> dict:
    from app.services.sessions_stats import get_stats

    try:
        return get_stats()
    except Exception:
        return {
            "total_sessions": 0,
            "total_messages": 0,
            "last_active_human": "unavailable",
        }


# Said under a dashboard answer to a command Hermes answers for a chat's
# session (v0.23), when the chat has no session yet.
def _in_a_chat_note(command: str, what: str) -> str:
    return f"In a chat, `{command}` shows {what} from Hermes. This new chat has no Hermes session yet."


def _status_markdown(*, new_chat: bool = False) -> str:
    from app.services.model import get_model_info
    from app.services.reasoning import get_reasoning_effort

    stats = _safe_stats()
    model = get_model_info()["current"]
    lines = [
        "## Hermes OS status",
        "",
        "- **Dashboard:** online",
        f"- **Model:** {model.get('display_name', model.get('default', 'unknown'))}",
        f"- **Provider:** {model.get('provider_display', model.get('provider', 'unknown'))}",
        f"- **Reasoning effort:** `{get_reasoning_effort()}`",
        f"- **Total sessions:** {stats['total_sessions']:,}",
        f"- **Total messages:** {stats['total_messages']:,}",
        f"- **Last active:** {stats['last_active_human']}",
    ]
    if new_chat:
        lines.extend(["", _in_a_chat_note("/status", "that chat's session, model and tokens")])
    return "\n".join(lines)


def _usage_markdown(args: str = "", *, new_chat: bool = False) -> str:
    if args.strip():
        return (
            "## Usage is read-only\n\n"
            "The web dashboard `/usage` command only shows current usage "
            "statistics. In Discord or the Hermes CLI, `/usage reset` doesn't clear "
            "counters: it spends one of your banked Codex rate-limit resets "
            "(openai-codex only), which restores your full 5-hour and weekly limits:\n\n"
            "- `/usage reset` — spend a reset, only once a limit is used up.\n"
            "- `/usage reset --force` — spend one even when no limit is used up.\n\n"
            "No settings were changed."
        )
    stats = _safe_stats()
    lines = [
        "## Usage",
        "",
        f"- **Total sessions:** {stats['total_sessions']:,}",
        f"- **Total messages:** {stats['total_messages']:,}",
        f"- **Last active:** {stats['last_active_human']}",
        "",
        "Token/cost breakdown is shown in the dashboard cards when available.",
    ]
    if new_chat:
        lines.extend(["", _in_a_chat_note("/usage", "that chat's token usage and rate limits")])
    return "\n".join(lines)


def _parse_insights_args(args: str) -> tuple[int, str | None]:
    tokens = shlex.split(args)
    days = 30
    days_set = False
    source = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--days":
            if days_set:
                raise ValueError("days may only be specified once")
            if index + 1 >= len(tokens) or tokens[index + 1].startswith("--"):
                raise ValueError("--days requires a value")
            try:
                days = int(tokens[index + 1])
            except ValueError as exc:
                raise ValueError("days must be an integer") from exc
            days_set = True
            index += 2
        elif token == "--source":
            if source is not None:
                raise ValueError("source may only be specified once")
            if index + 1 >= len(tokens) or tokens[index + 1].startswith("--"):
                raise ValueError("--source requires a value")
            source = tokens[index + 1]
            index += 2
        elif token.startswith("--"):
            raise ValueError("unknown option")
        else:
            if days_set:
                raise ValueError("days may only be specified once")
            try:
                days = int(token)
            except ValueError as exc:
                raise ValueError("days must be an integer") from exc
            days_set = True
            index += 1

    if not 1 <= days <= 3650:
        raise ValueError("days must be between 1 and 3650")
    if source is not None and re.fullmatch(INSIGHTS_SOURCE_PATTERN, source) is None:
        raise ValueError("source must be a safe platform slug")
    return days, source


def _insights_markdown(args: str) -> str:
    from app.hermes_cli import run_hermes

    try:
        days, source = _parse_insights_args(args)
    except ValueError:
        return "\n".join([
            "## Invalid `/insights` arguments",
            "",
            "Use `/insights [days] [--source SOURCE]`, where days is between 1 and 3650",
            "and SOURCE contains only letters, numbers, underscores, or hyphens.",
        ])
    cli_args = ["insights", "--days", str(days)]
    if source is not None:
        cli_args.extend(["--source", source])
    try:
        # Drop blank leading lines only: the first line's indentation aligns
        # the CLI's box border with the lines below it.
        output = re.sub(r"\A(?:[ \t]*\n)+", "", run_hermes(*cli_args, timeout=30).rstrip())
    except Exception as exc:
        logger.error("Hermes insights CLI raised %s", type(exc).__name__)
        return "\n".join([
            "## Hermes insights unavailable",
            "",
            "The read-only Hermes CLI could not return insights right now. Please try again.",
        ])
    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
    if first_line.lower().startswith("error generating insights:"):
        logger.warning("Hermes insights CLI returned an error marker")
        return "\n".join([
            "## Hermes insights unavailable",
            "",
            "The read-only Hermes CLI could not return insights right now. Please try again.",
        ])
    scope = [f"- **Days:** `{days}`"]
    if source is not None:
        scope.append(f"- **Source:** `{source}`")
    longest_backtick_run = max((len(run) for run in re.findall(r"`+", output)), default=0)
    fence = "`" * max(3, longest_backtick_run + 1)
    return "\n".join([
        "## Hermes insights",
        "",
        *scope,
        "",
        f"{fence}text",
        output,
        fence,
    ])


def _reasoning_markdown(args: str, *, new_chat: bool = False) -> str:
    """Reasoning effort, read-only. *new_chat*: Hermes sets it per chat
    (v0.23), and this chat has no Hermes session yet."""
    from app.services.reasoning import EFFORT_CHOICES, get_reasoning_effort

    current = get_reasoning_effort()
    # What the dropdown offers, "default" included.
    levels = ", ".join(f"`{level}`" for level in EFFORT_CHOICES)
    lines = [
        "## Reasoning effort",
        "",
        f"- **Current:** `{current}`",
        f"- **Available:** {levels}",
        "",
    ]
    if new_chat:
        lines.extend([
            "In a chat, `/reasoning <level>` sets that chat's effort through Hermes (with `--global`, "
            "the default for every chat, once you confirm). This new chat has no Hermes session yet: "
            "send a message first, or set the default with the reasoning dropdown beside the chat box.",
        ])
        if args:
            lines.extend(["", f"Nothing was changed: `{_normalize_markdown_text(args)}` wasn't sent."])
        return "\n".join(lines)
    lines.extend([
        "The dashboard `/reasoning` command is read-only so a typed chat command does not silently change Discord or terminal Hermes sessions.",
        "Use the reasoning dropdown beside the chat box when you intentionally want to change the agent-wide setting.",
    ])
    if args:
        lines.extend([
            "",
            f"Ignored requested value `{args}` for safety.",
        ])
    return "\n".join(lines)


def _cron_time(value: str) -> str:
    """Format a `hermes cron list` timestamp like the Tasks card: 2026-10-07 19:43."""
    if value in ("", "-"):
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


# `/cron <action> <job>`: what web chat does to one job, as the Tasks card's
# buttons do (routers/actions.py perform_cron_action); Hermes's CLI spells
# remove "rm" and "delete" too (cli_cron_lines.py _CRON_SUBCOMMANDS).
CRON_JOB_ACTIONS = {"pause": "pause", "resume": "resume", "run": "run",
                    "remove": "remove", "rm": "remove", "delete": "remove"}
_CRON_DONE_HEADINGS = {"pause": "Cron job paused", "resume": "Cron job resumed",
                       "run": "Cron job run", "remove": "Cron job removed"}


def _cron_usage_markdown() -> str:
    return "\n".join([
        "## `/cron` in web chat",
        "",
        "- `/cron` or `/cron list` — list the jobs.",
        "- `/cron pause <job>` / `/cron resume <job>` — stop or restart a job's schedule.",
        "- `/cron run <job>` — run a job now.",
        "- `/cron remove <job>` — delete a job (asks first).",
        "",
        "`<job>` is a job's id or name, as `/cron list` shows them. To create or edit a job, use `/cron add` "
        "or `/cron edit` in the Hermes CLI, or ask Hermes in a message.",
        "",
        "Nothing was changed.",
    ])


def _find_cron_job(jobs: list[dict], ref: str) -> tuple[dict | None, list[dict]]:
    """The job *ref* names, as Hermes's resolve_job_ref finds it (cron/jobs.py):
    its exact id, else its name in any case; else None, with the jobs it could
    be when more than one has that name (Hermes's AmbiguousJobReference)."""
    by_id = next((job for job in jobs if job["id"] == ref), None)
    if by_id is not None:
        return by_id, []
    lowered = ref.lower()
    named = [job for job in jobs if (job.get("name") or "").lower() == lowered]
    return (named[0], []) if len(named) == 1 else (None, named)


def _cron_job_line(job: dict) -> str:
    name = job.get("name") or job["id"]
    # A paused job keeps its last scheduled time, which is in the past.
    if job["state"] == "paused":
        next_run = "paused"
    else:
        next_run = _cron_time(job.get("next_run") or "") or "not scheduled"
        # Hermes's `Overdue:` row: that run is past and the job hasn't fired.
        if job.get("hermes_overdue"):
            next_run += " (overdue)"
    last_run = " ".join(
        part for part in (_cron_time(job.get("last_run") or ""), job.get("last_status")) if part
    )
    return (
        f"- **{name}** (`{job['id']}`, {job['state']}) — next: {next_run}; "
        f"last: {last_run or 'no previous run'}"
    )


def _cron_action_markdown(subcommand: str, ref: str, text: str, confirm: str) -> tuple[str, str]:
    """`/cron <subcommand> <ref>` (*text* as typed): (the answer, a confirm
    token when it asks first). A removal asks first; its button sends *text*
    again with the token (take_confirmation)."""
    from app.routers.actions import perform_cron_action
    from app.services.tasks import AMBIGUOUS_JOB, get_cron_jobs

    action = CRON_JOB_ACTIONS[subcommand]
    if not ref:
        return "\n".join([
            f"## `/cron {subcommand}` needs a job",
            "",
            f"Usage: `/cron {subcommand} <job>`, with a job's id or name as `/cron list` shows them.",
            "",
            "Nothing was changed.",
        ]), ""
    try:
        # A change goes by the jobs as they are now, not the Tasks card's
        # cached list (a job renamed or added since).
        get_cron_jobs.cache_clear()
        jobs = get_cron_jobs()
    except Exception as exc:
        logger.exception("/cron couldn't load cron jobs")
        return f"## Cron jobs\n\nCould not load cron jobs: {_escape_markdown(section_error_message(exc))}", ""
    job, candidates = _find_cron_job(jobs, ref)
    if job is None:
        if candidates:
            return "\n".join([
                f"## More than one cron job matches {_markdown_code(ref)}",
                "",
                *(_cron_job_line(candidate) for candidate in candidates),
                "",
                f"Name one by its id: `/cron {subcommand} <id>`. Nothing was changed.",
            ]), ""
        return "\n".join([
            f"## No cron job {_markdown_code(ref)}",
            "",
            "No cron job has that id or name. `/cron list` shows them. Nothing was changed.",
        ]), ""
    if job.get("ambiguous"):
        return "\n".join([
            "## Cron job not changed",
            "",
            f"Couldn't {action} {_markdown_code(job['id'])}: {AMBIGUOUS_JOB}. Nothing was changed.",
        ]), ""
    name = job.get("name") or job["id"]
    # The question is about this job: its answer removes it, and nothing else
    # its name finds by then (a job renamed or added since asks again).
    asked = f"{text}\0{job['id']}"
    if action == "remove" and not take_confirmation(confirm, asked):
        return "\n".join([
            f"## Remove cron job {_markdown_code(name)}?",
            "",
            _cron_job_line(job),
            "",
            "Removing it deletes the job from Hermes: it won't run again, and the Tasks card drops it. "
            "Nothing was changed yet. To go ahead, use the button below.",
        ]), confirmation_token(asked)
    message, ok = perform_cron_action(job["id"], action)
    lines = [f"## {_CRON_DONE_HEADINGS[action] if ok else 'Cron job not changed'}", "", _escape_markdown(message)]
    if ok and action != "remove":
        current = next((item for item in _safe_cron_jobs() if item["id"] == job["id"]), None)
        if current is not None:
            lines.extend(["", _cron_job_line(current)])
    lines.extend(["", "The Tasks card on Home shows it too."])
    return "\n".join(lines), ""


def _safe_cron_jobs() -> list[dict]:
    from app.services.tasks import get_cron_jobs

    try:
        return get_cron_jobs()
    except Exception:
        return []


def _cron_reply(args: str, text: str = "", confirm: str = "") -> tuple[str, str]:
    """`/cron [args]`: (the answer, a confirm token when it asks first)."""
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    subcommand = (tokens[0] if tokens else "").lower()
    if subcommand in CRON_JOB_ACTIONS:
        return _cron_action_markdown(subcommand, " ".join(tokens[1:]).strip(), text, confirm)
    return _cron_markdown(args), ""


def _cron_markdown(args: str = "") -> str:
    from app.services.tasks import get_cron_jobs

    CMD_LIST = frozenset({"list", ""})
    tokens = args.split()
    subcommand = (tokens[0] if tokens else "").lower()
    valid = subcommand in CMD_LIST and len(tokens) <= 1
    if not valid:
        return _cron_usage_markdown()

    try:
        jobs = get_cron_jobs()
    except Exception as exc:
        # Worded like the Tasks card: a CLI failure by its message, anything
        # else by a generic line pointing at this log.
        logger.exception("/cron couldn't load cron jobs")
        return f"## Cron jobs\n\nCould not load cron jobs: {_escape_markdown(section_error_message(exc))}"
    if not jobs:
        return "## Cron jobs\n\nNo cron jobs found."
    return "\n".join(["## Cron jobs", "", *(_cron_job_line(job) for job in jobs)])


def _shorten(value: object, limit: int) -> str:
    """*value* on one line, cut at the last word boundary within *limit*
    characters and marked "…" (a single longer word is cut inside it)."""
    text = _normalize_markdown_text(value)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if text[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:—–-") + "…"


def _skills_markdown(form: str = "") -> str:
    """Installed skills; *form* is a `/skills` form Hermes doesn't run for
    web chat (search, install, ...), and the list says so."""
    from app.services.skills import list_skills

    if form:
        note = (
            f"Hermes doesn't run `/skills {_normalize_markdown_text(form)}` for web chat. Here `/skills` "
            "lists the installed skills, and `/skills pending`, `diff`, `approve`, `reject` and "
            "`approval` review what Hermes has staged. Search and install skills from the Skills card "
            "or the Hermes CLI."
        )
        return f"{_skills_markdown()}\n\n{note}"

    try:
        skills = list_skills()
    except OSError as exc:
        # An unreadable skills folder: not "Installed skills: 0".
        logger.warning("Couldn't list skills for /skills: %s", exc)
        return "\n".join([
            "## Skills unavailable",
            "",
            "The skills folder (`~/.hermes/skills`) couldn't be read, so its skills can't be listed."
            " Check its permissions, then try `/skills` again.",
        ])
    lines = ["## Skills", "", f"Installed skills: **{len(skills)}**"]
    if skills:
        lines.extend(["", "Examples:"])
        for skill in skills[:12]:
            lines.append(f"- `{skill['name']}` — {_shorten(skill['description'], 90)}")
    return "\n".join(lines)


def _active_profile() -> str:
    """The sticky profile (`hermes profile use`) the CLI and ACP agent run under."""
    from app.config import HERMES_HOME

    try:
        name = (HERMES_HOME / "active_profile").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "default"
    return name or "default"


def _profile_markdown(base_url: str = "") -> str:
    lines = [
        "## Profile",
        "",
        f"- **Active Hermes profile:** {_markdown_code(_active_profile())}",
        f"- **Dashboard:** {settings.current().product.name} Dashboard on {agent_context.LOCAL_AGENT.place}",
    ]
    if base_url:
        lines.append(f"- **Dashboard URL:** {_markdown_code(base_url.rstrip('/'))}")
    return "\n".join(lines)


def _tools_markdown(*, new_chat: bool = False) -> str:
    if new_chat:
        return "\n".join([
            "## Tools",
            "",
            "In a chat, `/tools` lists the tools Hermes has there, by toolset. This new chat has no "
            "Hermes session yet: send a message first.",
            "",
            "To enable/disable toolsets globally, use `hermes tools` in a terminal.",
        ])
    return "\n".join([
        "## Tools",
        "",
        "Dashboard chat uses Hermes through ACP, so normal tool use happens inside the Hermes turn.",
        "To enable/disable toolsets globally, use `hermes tools` in a terminal or the Hermes dashboard controls when available.",
    ])


def _unknown_command_markdown(command: str, *, registry_loaded: bool = True) -> str:
    # Suggest, never execute: a prefix is only a hint toward the exact name.
    known = set(COMMANDS) | set(ALIASES) | ACP_PASSTHROUGH_COMMANDS | runnable_commands()
    suggestions = sorted(name for name in known if name.startswith(command)) if len(command) > 1 else []
    lines = [f"## Unknown slash command `{command}`", ""]
    if suggestions:
        lines.extend([f"Did you mean {', '.join(f'`{name}`' for name in suggestions)}?", ""])
    if not registry_loaded:
        lines.extend([
            "Hermes' command list couldn't be loaded, so only dashboard commands are recognised right now.",
            "",
        ])
    lines.append(
        "Use `/commands` to see supported dashboard commands, or start with `//` to send slash-prefixed text as a normal chat message."
    )
    return "\n".join(lines)


def _unsupported_command_markdown(command: str, entry: dict, policy: CommandPolicy | None = None) -> str:
    """Why web chat doesn't run *command*: the reason web chat has (voice
    needs audio, say), or else the surface Hermes keeps it to, and where to
    go instead."""
    if policy is not None and policy.reason:
        why = policy.reason
    else:
        if entry.get("cli_only"):
            where = "the Hermes CLI"
        elif entry.get("gateway_only"):
            where = "Discord"
        else:
            where = "Discord or the Hermes CLI"
        why = f"Hermes recognises `{command}`, but web chat can't run it. Use it in {where} instead."
        if policy is not None and policy.hint:
            why = f"{why} {policy.hint}"
    return "\n".join([
        f"## `{command}` isn't supported in web chat",
        "",
        why,
        "",
        "Nothing was sent to Hermes. Use `/commands` to see what works here.",
    ])


def _refused_form_markdown(command: str, form: str, reason: str = "") -> str:
    """A form of a command Hermes runs that it doesn't run for web chat, or
    (*reason*) one web chat does only in another form (`/plugins update`)."""
    shown = _normalize_markdown_text(form)
    why = reason or (
        f"Hermes runs `{command}` for web chat, but not `{command} {shown}`: its gateway keeps that "
        "form to Discord and the Hermes CLI."
    )
    return "\n".join([
        f"## {_markdown_code(f'{command} {shown}')} isn't supported in web chat",
        "",
        why,
        "",
        "Nothing was sent to Hermes.",
    ])


def _needs_session_markdown(command: str) -> str:
    return "\n".join([
        f"## `{command}` needs a chat",
        "",
        f"`{command}` works on this chat's Hermes session, and a new chat has none until its first "
        "message. Send a message first.",
        "",
        "Nothing was sent to Hermes.",
    ])


def confirm_markdown(text: str, question: str) -> str:
    """What web chat asks before it sends *text* (command_policy's confirm)."""
    return "\n".join([
        f"## Send `{_normalize_markdown_text(text)}` to Hermes?",
        "",
        question,
        "",
        "Nothing was sent yet. To go ahead, use the button below.",
    ])


# A confirmed command goes out with a token from its question: good once, for
# that exact text in the chat it was asked in, for CONFIRM_TTL_S (routers/chat.py,
# chat_command_result.html). The token can carry what the question showed (its
# payload), so the answer does that and not what the same text means by then.
CONFIRM_TTL_S = 600.0
_MAX_CONFIRMATIONS = 64
# token -> ((text, chat), payload, until)
_confirmations: dict[str, tuple[tuple[str, str], dict, float]] = {}
_confirmations_lock = threading.Lock()


def confirmation_token(text: str, *, chat: str = "", payload: dict | None = None) -> str:
    """A token that lets *text* be sent once in *chat*, without being asked
    again. *chat* names the chat the question was asked in ("" for none:
    routers/chat.py passes web_chat_commands.confirm_chat). *payload*: what the
    question showed, as a dict of plain values (a full hash, an id, a mode);
    it is kept here with the token, never sent to the browser, and
    take_confirmation_payload hands it back."""
    token = secrets.token_urlsafe(16)
    now = time.monotonic()
    with _confirmations_lock:
        for stale in [key for key, (*_bound, until) in _confirmations.items() if until <= now]:
            del _confirmations[stale]
        while len(_confirmations) >= _MAX_CONFIRMATIONS:
            del _confirmations[next(iter(_confirmations))]
        _confirmations[token] = ((text, chat), dict(payload or {}), now + CONFIRM_TTL_S)
    return token


def take_confirmation_payload(token: str, text: str, *, chat: str = "") -> dict | None:
    """The payload *token* was issued with ({} for none) if it confirms
    sending *text* in *chat* now; None if it doesn't (unknown, spent, expired,
    or issued for other text or another chat). A token is good once: any take
    spends it, a mismatched one too."""
    if not token:
        return None
    with _confirmations_lock:
        entry = _confirmations.pop(token, None)
    if entry is None:
        return None
    bound, payload, until = entry
    if bound != (text, chat) or until <= time.monotonic():
        return None
    return payload


def take_confirmation(token: str, text: str, *, chat: str = "") -> bool:
    """Whether *token* confirms sending *text* in *chat* now; a token is good
    once. (take_confirmation_payload also hands back what it was issued with.)"""
    return take_confirmation_payload(token, text, chat=chat) is not None


def _queue_management_markdown(subcommand: str) -> str:
    return "\n".join([
        f"## `/queue {subcommand}` isn't supported in web chat",
        "",
        "Web chat can't edit or reorder queued messages. Remove one with `/queue rm <N>` "
        "(`/queue list` numbers them) and queue it again with `/queue <prompt>`.",
        "",
        f"Nothing was changed. To ask Hermes something that starts with \"{subcommand}\", "
        "send it as a normal message.",
    ])


QUEUE_REMOVE_VERBS = frozenset({"rm", "remove", "delete", "del", "pop"})


def _queued_text(job: dict) -> str:
    """What a queued turn sends, as /queue lists it: a `/queue <prompt>` send
    by its prompt alone (an edited one already says its new text)."""
    text = message_label(job.get("visible_text") or job.get("text_in") or "")
    parsed = parse_slash_command(text)
    return queue_prompt(parsed[1]) if parsed is not None and parsed[0] == "/queue" else text


def _queued_line(index: int, job: dict) -> str:
    text = _escape_markdown(_shorten(_queued_text(job), 100))
    sent = " — already sent to Hermes, runs next" if job.get("adopted_prompt") is not None else ""
    return f"{index}. {text}{sent}"


# The job ids each chat was last shown with numbers (/queue list and move), by
# session: what `/queue rm 2` means by 2. For the last QUEUES_SHOWN_MAX chats;
# read and changed on the event loop only, as the queues are.
QUEUES_SHOWN_MAX = 200
_queues_shown: dict[str, list[str]] = {}


def _queue_was_shown(session_id: str, queued: list[dict]) -> None:
    _queues_shown.pop(session_id, None)
    if queued:
        _queues_shown[session_id] = [job["job_id"] for job in queued]
        if len(_queues_shown) > QUEUES_SHOWN_MAX:
            del _queues_shown[next(iter(_queues_shown))]


def _stale_number_markdown(session_id: str, queued: list[dict], *numbers: int | None) -> str:
    """The answer when one of *numbers* isn't the message the chat was last
    shown under it (one ran, or was removed or added since): the queue as it
    is now. "" when they still are, or no numbers were shown."""
    shown = _queues_shown.get(session_id)
    if shown is None:
        return ""

    def named(job_ids: list[str], number: int | None) -> str | None:
        return job_ids[number - 1] if number is not None and 1 <= number <= len(job_ids) else None

    current = [job["job_id"] for job in queued]
    if all(named(shown, number) == named(current, number) for number in numbers):
        return ""
    _queue_was_shown(session_id, queued)
    if not queued:
        return "\n".join([
            "## The queue has changed",
            "",
            "Nothing was changed: the messages listed before ran or were removed. Nothing is queued in this chat now.",
        ])
    return "\n".join([
        "## The queue has changed",
        "",
        "Nothing was changed, because the numbers have moved since they were last shown. The queue is now:",
        "",
        *(_queued_line(index, job) for index, job in enumerate(queued, 1)),
        "",
        "Send the command again with a number from this list.",
    ])


def run_queue_command(verb: str, rest: str, session_id: str) -> str:
    """Answer `/queue <verb> <rest>` from the chat's own queue: the turns
    waiting in *session_id* behind its running one ("" for a new chat whose
    first turn has no session yet). The chat's queued turns show as waiting
    bubbles; a removed one ends there as removed.

    Reads and changes the job table: call it on the event loop, never from a
    worker thread (unlike run_dashboard_slash_command).
    """
    from app.services import chat

    queued = chat.queued_session_jobs(session_id) if session_id else []
    if verb in {"list", "ls", "show"}:
        _queue_was_shown(session_id, queued)
        if not queued:
            return "\n".join([
                "## Nothing queued",
                "",
                "Nothing is queued in this chat. While Hermes works, `/queue <prompt>` queues a "
                "message to run once the current turn ends.",
            ])
        return "\n".join([
            f"## Queued in this chat ({len(queued)})",
            "",
            *(_queued_line(index, job) for index, job in enumerate(queued, 1)),
            "",
            "Each runs after the one before it ends. `/queue rm <N>` removes one, `/queue clear` all of them.",
        ])
    if verb == "clear":
        kept = sum(1 for job in queued if job.get("adopted_prompt") is not None)
        removed = chat.clear_queued_jobs(session_id) if session_id else 0
        _queues_shown.pop(session_id, None)
        lines = [
            "## Queue cleared" if removed else "## Nothing to clear",
            "",
            f"Removed {removed} {plural(removed, 'queued message')}." if removed else "Nothing is queued in this chat.",
        ]
        if kept:
            lines.append(f"{kept} {plural(kept, 'message')} already sent to Hermes still {plural(kept, 'runs', 'run')} next.")
        return "\n".join(lines)
    if verb in QUEUE_REMOVE_VERBS:
        number = rest.split(maxsplit=1)[0] if rest.strip() else ""
        if not number:
            return "\n".join([
                f"## `/queue {verb}` needs a number",
                "",
                f"Usage: `/queue {verb} <N>`. `/queue list` numbers the queued messages.",
            ])
        index = chat.list_number(number)
        if stale := _stale_number_markdown(session_id, queued, index):
            return stale
        if index is None or not 1 <= index <= len(queued):
            return _no_queued_message_markdown(number, len(queued))
        job = queued[index - 1]
        if not chat.remove_queued_job(job["job_id"], session_id):
            return "\n".join([
                f"## Queued message {index} can't be removed",
                "",
                "Hermes already has it (it was a `/steer` Hermes made its next message), so it runs "
                "once the current turn ends.",
            ])
        return "\n".join([
            f"## Removed queued message {index}",
            "",
            _escape_markdown(_shorten(_queued_text(job), 200)),
        ])
    if verb in QUEUE_EDIT_VERBS:
        return _queue_edit_markdown(verb, rest, session_id, queued)
    if verb == "move":
        return _queue_move_markdown(rest, session_id, queued)
    return _queue_management_markdown(verb)


QUEUE_EDIT_VERBS = frozenset({"edit", "set"})
# An item number, as /queue list numbers them: ASCII digits only (str.isdigit
# takes "²" and "٣", which int() then refuses).
_QUEUE_NUMBER = re.compile(r"[0-9]+")
# /queue edit and move change what the chat's waiting bubbles show
# (routers/chat.py sends the queue along: queue_sync_view).
QUEUE_REORDER_VERBS = QUEUE_EDIT_VERBS | {"move"}
# What a queued message that can't be edited or moved is (chat.edit_queued_job).
_QUEUE_FIXED = {
    "sent": "Hermes already has it (it was a `/steer` Hermes made its next message), so it runs as it was sent.",
    "started": "It is starting now (the turn before it just ended), so it runs as it was sent.",
    "handoff": "It runs a Daily Overview suggestion, which runs as it was suggested: remove it with "
               "`/queue rm {index}` instead.",
    "gone": "It isn't waiting any more: it ran, or was removed.",
}


def _queue_edit_markdown(verb: str, rest: str, session_id: str, queued: list[dict]) -> str:
    """`/queue edit N <prompt>`: queued message N says <prompt> instead (Hermes's
    CLI _queue_edit). It keeps its place in the queue."""
    from app.services import chat

    bits = rest.split(None, 1)
    if len(bits) != 2 or not _QUEUE_NUMBER.fullmatch(bits[0]):
        return "\n".join([
            f"## `/queue {verb}` needs a number and the new text",
            "",
            f"Usage: `/queue {verb} <N> <new prompt>`. `/queue list` numbers the queued messages.",
        ])
    index, text = chat.list_number(bits[0]), bits[1].strip()
    if text.startswith("/"):
        return _slash_prompt_markdown("/queue")
    if stale := _stale_number_markdown(session_id, queued, index):
        return stale
    if index is None or not 1 <= index <= len(queued):
        return _no_queued_message_markdown(bits[0], len(queued))
    status = chat.edit_queued_job(queued[index - 1]["job_id"], session_id, text)
    if status != "edited":
        return "\n".join([
            f"## Queued message {index} can't be edited",
            "",
            _QUEUE_FIXED[status].format(index=index),
        ])
    return "\n".join([
        f"## Updated queued message {index}",
        "",
        _escape_markdown(_shorten(text, 200)),
    ])


def _queue_move_markdown(rest: str, session_id: str, queued: list[dict]) -> str:
    """`/queue move A B`: queued message A runs as number B (Hermes's CLI
    _queue_move); the ones between shift up or down by one."""
    from app.services import chat

    bits = rest.split()
    if len(bits) != 2 or not all(_QUEUE_NUMBER.fullmatch(bit) for bit in bits):
        return "\n".join([
            "## `/queue move` needs two numbers",
            "",
            "Usage: `/queue move <from> <to>`. `/queue list` numbers the queued messages.",
        ])
    source, destination = chat.list_number(bits[0]), chat.list_number(bits[1])
    if stale := _stale_number_markdown(session_id, queued, source, destination):
        return stale
    if source is None or destination is None:
        status = "out_of_range"  # more digits than a queue's numbers have
    else:
        status = chat.move_queued_job(session_id, source, destination)
    if status == "out_of_range":
        return "\n".join([
            "## Queue move out of range",
            "",
            f"This chat has {len(queued)} {plural(len(queued), 'queued message')}. `/queue list` numbers them.",
        ])
    if status != "moved":
        return "\n".join([
            f"## Queued message {source} can't move to {destination}",
            "",
            "Hermes runs a message it already has (a `/steer` it made the chat's next message), or one "
            "that is starting, where it is: move the ones behind it, or remove one with `/queue rm N`.",
        ])
    moved = chat.queued_session_jobs(session_id)
    _queue_was_shown(session_id, moved)
    return "\n".join([
        f"## Moved queued message {source} to {destination}",
        "",
        *(_queued_line(index, job) for index, job in enumerate(moved, 1)),
    ])


def _no_queued_message_markdown(number: str, count: int) -> str:
    """No queued message has *number*, as it was typed (it may be no number
    web chat reads, chat.list_number: shown cut short then)."""
    return "\n".join([
        f"## No queued message {_escape_markdown(_shorten(number, 20))}",
        "",
        f"This chat has {count} {plural(count, 'queued message')}. `/queue list` numbers them.",
    ])


def queue_sync_view(session_id: str) -> dict:
    """What the page's waiting bubbles show now, in their order (chat.js
    syncQueuedTurns), after a `/queue edit` or `/queue move`. Reads the job
    table: call it on the event loop."""
    from app.services import chat
    from app.services.projects import visible_chat_text

    queued = chat.queued_session_jobs(session_id) if session_id else []
    return {"queue_sync": {"jobs": [
        {"job": job["job_id"], "text": visible_chat_text(job.get("visible_text") or job.get("text_in") or "")}
        for job in queued
    ]}}


def steer_reply_markdown(ack: str) -> str:
    """The chat's answer once Hermes has a steer for the running turn."""
    return "\n".join([
        _escape_markdown(ack),
        "",
        "Hermes reads it after the run's next tool call, without stopping the run.",
    ])


def _prompt_usage_markdown(command: str) -> str:
    return "\n".join([
        f"## `{command}` needs a prompt",
        "",
        f"Usage: `{command} <prompt>`. Nothing was sent to Hermes.",
    ])


def _slash_prompt_markdown(command: str) -> str:
    if command == "/queue":
        # A queued prompt goes out as the next message once the run ends, and
        # Hermes runs a message that is a command as that command.
        why = (
            "A queued prompt goes to Hermes as a message of its own once the current run ends, and "
            "Hermes runs a message that starts with `/` as that command, without web chat's checks: "
            "`/queue /model x` would switch this chat's model past `/model`'s provider check."
        )
    else:
        # Hermes hands a steer to the running turn as text: `/steer /model x`
        # wouldn't run /model, it would tell the agent "/model x".
        why = (
            "Hermes hands a steer to the running turn as text, so `/steer /model x` wouldn't run "
            "`/model`: the agent would read \"/model x\"."
        )
    return "\n".join([
        f"## `{command}` can't send a slash command",
        "",
        f"{why} Send slash commands on their own; to send text that starts with `/`, put a word before it.",
        "",
        "Nothing was sent to Hermes.",
    ])


def _not_run_here_markdown(command: str, policy: CommandPolicy) -> str:
    """Web chat's answer to a command it doesn't run (policy "refused" or
    "unknown")."""
    if policy.action == "unknown":
        return _unknown_command_markdown(command, registry_loaded=policy.registry_loaded)
    try:
        entry = find_registry_command(command) or {}
    except RegistryUnavailable:
        entry = {}
    return _unsupported_command_markdown(command, entry, policy)


# Recognised commands web chat can't execute; each points at what to use
# instead. /retry, /undo and /debug only for a Hermes whose command list has
# no gateway verdicts (v0.22 and older, or a list that can't be loaded): from
# v0.23 web chat sends them to Hermes (command_policy).
GUIDANCE_MARKDOWN: dict[str, str] = {
    "/retry": "\n".join([
        "## `/retry`",
        "",
        "Web chat sends `/retry` only to a Hermes that runs it for web chat (v0.23 and later), "
        "and this Hermes's command list doesn't say it does.",
        "",
        "- **Failed turn:** use the **Retry** button on that turn to send it again.",
        "- **Finished turn:** send the message again.",
        "",
        "`/retry` itself works in Discord and the Hermes CLI.",
    ]),
    "/undo": "\n".join([
        "## `/undo`",
        "",
        "Web chat sends `/undo` only to a Hermes that runs it for web chat (v0.23 and later), "
        "and this Hermes's command list doesn't say it does.",
        "",
        "- To start over, use `/new` or **+ New chat**. This conversation stays under Past sessions.",
        "- `/undo [N]` works in Discord and the Hermes CLI, on the sessions there.",
    ]),
    # Hermes answers /btw from a side copy of the conversation (its gateway's
    # prompt.btw). Web chat asks through that call where Hermes offers it to
    # an app (the export's gateway_rpc, v0.23.2); a fork wouldn't do (it
    # stays a session of its own, and only between runs).
    "/btw": "\n".join([
        "## `/btw`",
        "",
        "This Hermes doesn't offer side questions to web chat. Hermes answers `/btw` from a side copy of the "
        "conversation that never enters it, and this Hermes's gateway has no call web chat can ask that "
        "through (a newer Hermes has).",
        "",
        "Instead, `/branch [name]` forks this chat on purpose and opens the fork, where you can ask. "
        "`/bg <question>` asks in a new chat of its own, without this chat's context.",
        "",
        "Nothing was sent to Hermes.",
    ]),
    "/debug": "\n".join([
        "## `/debug`",
        "",
        "Web chat can't build a Hermes debug report. For this dashboard's chat, the running-jobs panel on the"
        " Hermes tab shows whether the Hermes connection is up and lists recent failed turns.",
        "",
        "To create a full debug report, run `/debug` in Discord or the Hermes CLI.",
    ]),
}

STOP_MARKDOWN = "\n".join([
    "## `/stop`",
    "",
    "To stop the turn running in this chat, use its **Stop** button.",
    "",
    "Nothing was sent to Hermes.",
])


def queue_prompt(args: str) -> str:
    """The prompt `/queue <args>` queues. Hermes' `/queue add <prompt>` queues
    <prompt> even when it is a queue command (`/queue add list` queues "list");
    its ACP `/queue` queues any text, so web chat sends it `/queue <prompt>`."""
    word, *rest = args.split(maxsplit=1) or [""]
    if word.lower() != "add":
        return args
    return rest[0] if rest else ""


def run_dashboard_slash_command(
    text: str, base_url: str = "", *, has_session: bool = True, confirm: str = ""
) -> SlashCommandResult | None:
    """Answer a dashboard slash command, or return None to send it to Hermes.

    *base_url* is the URL the chat page was requested on, for `/profile`.
    *has_session*: the chat has a Hermes session (or a turn that is getting
    one); in a new chat, commands about the chat's session are answered here
    (command_policy's local_in_new_chat and needs_session). *confirm* is the
    token a command asked about first came back with (`/cron remove`).
    """
    parsed = parse_slash_command(text)
    if parsed is None:
        return None
    command, args = parsed
    if command == "/queue":
        subcommand = unsupported_subcommand("queue", args)
        if subcommand:
            return SlashCommandResult(command, _queue_management_markdown(subcommand))
        verb = queue_subcommand(args)
        if verb:
            rest = args.split(maxsplit=1)[1] if len(args.split(maxsplit=1)) > 1 else ""
            return SlashCommandResult(command, "", queue_action=(verb, rest))
        args = queue_prompt(args)
    if command in ACP_PROMPT_COMMANDS and not args:
        # Hermes would run a turn on no prompt.
        return SlashCommandResult(command, _prompt_usage_markdown(command))
    if command in ACP_PROMPT_COMMANDS and args.startswith("/"):
        # A queued prompt is sent as its own message later, which Hermes runs
        # as a command when it is one: `/queue /model x` would switch the
        # session's model without /model's provider and unlisted-ID checks.
        # A steer is read as text, so it would never run the command it names.
        return SlashCommandResult(command, _slash_prompt_markdown(command))
    if command in ACP_PROMPT_COMMANDS:
        return None
    if command == "/usage" and args.strip():
        # Every argument Hermes takes is `reset`, which spends a Codex rate-
        # limit reset, and its gateway refuses them all for web chat.
        return SlashCommandResult(command, _usage_markdown(args))
    policy = command_policy(command, args)
    new_chat = policy.gateway and not has_session
    if policy.action == "forward":
        if new_chat and policy.needs_session:
            return SlashCommandResult(command, _needs_session_markdown(command))
        if not (new_chat and policy.local_in_new_chat):
            return None
    elif policy.action == "refused_form":
        return SlashCommandResult(command, _refused_form_markdown(command, policy.form, policy.reason))
    elif policy.action in ("refused", "unknown"):
        return SlashCommandResult(command=command, markdown=_not_run_here_markdown(command, policy))
    if command not in COMMANDS:
        # Answered here, but web chat has no answer of its own for it.
        return SlashCommandResult(command=command, markdown=_not_run_here_markdown(
            command, CommandPolicy(policy.name, "unknown")))

    if command in CHAT_ACTION_COMMANDS and policy.action == "local":
        # Done in Hermes's place on the event loop (web_chat_commands.py);
        # a /btw this Hermes doesn't offer is answered with guidance below.
        return SlashCommandResult(command, "", chat_action=(command, args))
    if command == "/help":
        return SlashCommandResult(command, _commands_markdown())
    if command == "/commands":
        return SlashCommandResult(command, _commands_markdown(args))
    if command == "/model":
        markdown, refresh_model, model_saved = _model_markdown(args)
        return SlashCommandResult(
            command, markdown, refresh_model=refresh_model, model_saved=model_saved
        )
    if command == "/status":
        return SlashCommandResult(command, _status_markdown(new_chat=new_chat))
    if command == "/usage":
        return SlashCommandResult(command, _usage_markdown(args, new_chat=new_chat))
    if command == "/insights":
        return SlashCommandResult(command, _insights_markdown(args))
    if command == "/reasoning":
        return SlashCommandResult(command, _reasoning_markdown(args, new_chat=new_chat))
    if command == "/cron":
        markdown, confirm_token = _cron_reply(args, text.strip(), confirm)
        return SlashCommandResult(command, markdown, confirm_token=confirm_token)
    if command == "/skills":
        return SlashCommandResult(command, _skills_markdown(_first_word(args) if policy.gateway else ""))
    if command == "/tools":
        return SlashCommandResult(command, _tools_markdown(new_chat=new_chat))
    if command == "/profile":
        return SlashCommandResult(command, _profile_markdown(base_url))
    if command == "/stop":
        return SlashCommandResult(command, STOP_MARKDOWN)
    if command == "/new":
        return SlashCommandResult(
            command,
            "## New chat\n\nSession id cleared. Your next normal message will start a fresh Hermes session.",
            reset_session=True,
        )
    return SlashCommandResult(command, GUIDANCE_MARKDOWN[command])


def _first_word(args: str) -> str:
    words = args.split(maxsplit=1)
    return words[0] if words else ""
