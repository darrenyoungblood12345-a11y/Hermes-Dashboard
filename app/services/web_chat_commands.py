"""Hermes commands web chat does itself (round 14).

Hermes v0.23's ACP is a viewer of its gateway, which refuses these for an app
attached to a session (tasks/round12-commands.md §1, the rows marked NEW):
/save, /branch (ACP leaves forking to the app: session/fork), /bg, /agents,
/sessions and /resume. Web chat does them in Hermes's place, with Hermes's
meaning and argument forms (hermes_cli/cli_commands_mixin.py,
cli_session_mixin.py, session_export.py):

- /save <json|md|html> [filename] [redact]  downloads this chat's session
- /branch [--here] [name]  forks it over ACP and opens the fork
- /bg <prompt>  runs the prompt in a new chat of its own
- /agents (/tasks)  lists what runs: this dashboard's turns, Hermes's tasks
- /sessions [list|<title or id>], /resume [<number, title or id>]  find and
  open a past chat

And web chat's own versions of Hermes commands its gateway keeps to the CLI or
Discord (2026-11-18, hermes_command_catalog WEB_VERSION_COMMANDS):

- /approve [all] [session|always], /deny [all] [reason]  answer the approval
  cards the chat's run waits on, as their buttons do
- /history [N]  the chat's last exchanges; /config [section]  config.yaml,
  read-only and redacted
- /copy [N], /paste, /image, /timestamps [on|off|status]  done in the browser:
  the reply's view says what (view["client"], chat.js runBrowserCommand)

The commands done through Hermes's own runtime (/btw, /restart, /update, ...:
HERMES_SIDE_COMMANDS) go to hermes_side_commands.py.

slash_commands.py routes them here (SlashCommandResult.chat_action), and
routers/chat.py renders the reply: Markdown, plus a view of links that open a
chat in place (partials/chat_command_view.html, chat.js). Called on the event
loop; state.db and the Hermes CLI are read in worker threads.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import importlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import yaml

from app.config import load_config_yaml
from app.db import (
    NON_CHAT_SOURCES,
    StateDbUnavailable,
    delegated_session_sql,
    query_state_db,
    read_state_db,
    state_db_columns,
    visible_sessions_sql,
)
from app.deps import plural
from app.services import chat, chat_permissions
from app.services.chat_files import message_label
from app.services.hermes_command_catalog import HERMES_SIDE_COMMANDS
from app.services.chat_redaction import REDACTED, redact_sensitive_data
from app.services.projects import visible_chat_text
from app.services.sessions import conversation_lineage, is_resumable, list_chat_sessions, session_surface
# The history view's own reads (sessions.get_session_messages): /save exports
# the chat as that view shows it.
from app.services.sessions import _read_display_rows, _shown_rows


@dataclass
class WebChatReply:
    """A command's answer: Markdown, and a view of links (chat_command_view.html).
    *busy*: refused because Hermes is working in this chat (the router says so
    as for any command Hermes runs only between turns). *confirm*: the command
    needs the user's OK first; the Markdown says what it will do, and this is
    the label of the button that does it (routers/chat.py runs the command
    again with confirmed=True once it is pressed).

    *confirm_payload* (with *confirm*): what the question showed, as a dict of
    plain values (a full checkpoint hash, card ids, a mode). The router keeps
    it on the server with the button's token (never in the page), and when
    that button is pressed, in the same chat, for the same text, the command
    runs with confirmed=True and payload= this dict. A command whose answer
    must do exactly what its question showed checks the payload against what
    is true now, and asks again (or says why not) when it no longer holds."""

    markdown: str = ""
    view: dict | None = None
    busy: bool = False
    confirm: str = ""
    confirm_payload: dict | None = None


def _code(value: object) -> str:
    text = " ".join(str(value).split())
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    padding = " " if len(fence) > 1 else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def _shorten(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if text[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:—–-") + "…"


def _escape(value: object) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#+\-|!])", r"\\\1", " ".join(str(value).split()))


def _elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _needs_chat(command: str, what: str) -> WebChatReply:
    return WebChatReply("\n".join([
        f"## `{command}` needs a chat",
        "",
        f"`{command}` {what}, and a new chat has none until its first message. Send a message first, or "
        "open a chat from Past sessions.",
        "",
        "Nothing was changed.",
    ]))


def _chat_session(session_id: str, pending_job: str) -> str:
    """The session the chat on screen is: the one it names, or the one its
    first turn resolved; "" while that turn has none yet. (Its queue may be
    another session's: chat_queue_key.)"""
    return session_id or chat.chat_queue_key("", pending_job)


def confirm_chat(session_id: str, pending_job: str) -> str:
    """The chat a confirm button's token is good in (routers/chat.py,
    slash_commands.confirmation_token): the chat's session, or the job of its
    first turn while that turn has none; "" for a new chat."""
    return _chat_session(session_id, pending_job) or pending_job


async def run_web_chat_command(command: str, args: str, *, session_id: str, pending_job: str,
                               confirmed: bool = False, payload: dict | None = None) -> WebChatReply:
    """Do *command* (a CHAT_ACTION_COMMANDS name, canonical) for the chat a send
    names (its session, or the job of its first turn: pending_job).
    *confirmed*: the user pressed the button of the reply that asked first
    (WebChatReply.confirm) for this very text, in this chat. *payload*: the
    confirm_payload that reply carried ({} for none, and when not confirmed);
    the command gets it as its own `payload` argument."""
    payload = dict(payload or {}) if confirmed else {}
    if command in SIDE_COMMANDS:
        return await _hermes_side(command, args, _chat_session(session_id, pending_job), confirmed, payload)
    if command == "/approve":
        return await _approve(args, session_id, pending_job, confirmed, payload)
    if command == "/deny":
        return await _deny(args, session_id, pending_job)
    if command == "/copy":
        return _copy(args)
    if command == "/paste":
        return _paste()
    if command == "/image":
        return _image(args)
    if command == "/timestamps":
        return _timestamps(args)
    if command == "/history":
        return await _history(args, _chat_session(session_id, pending_job))
    if command == "/config":
        return await _config(args)
    if command == "/agents":
        return await _agents(_chat_session(session_id, pending_job))
    if command == "/save":
        return await _save(args, session_id, pending_job)
    if command == "/branch":
        return await _branch(args, session_id, pending_job)
    if command == "/bg":
        return await _bg(args)
    if command == "/sessions":
        return await _sessions(args, session_id, pending_job)
    if command == "/resume":
        return await _resume(args, session_id, pending_job)
    raise ValueError(f"not a web chat command: {command}")


# ---- Commands done through Hermes's runtime (hermes_side_commands.py) -----------

SIDE_COMMANDS = frozenset(f"/{name}" for name in HERMES_SIDE_COMMANDS)
SIDE_MODULE = "app.services.hermes_side_commands"


def _not_in_this_build(command: str) -> WebChatReply:
    return WebChatReply("\n".join([
        f"## `{command}` isn't available in this build",
        "",
        f"This dashboard doesn't have its `{command}` yet. Use it in the Hermes CLI meanwhile.",
        "",
        "Nothing was sent to Hermes.",
    ]))


async def _hermes_side(command: str, args: str, session: str, confirmed: bool, payload: dict) -> WebChatReply:
    """A command done through Hermes's own runtime: hermes_side_commands.py
    (imported here, when one is run), with the chat's session ("" for a new
    chat). A dashboard without it, or without that command, says so."""
    try:
        side = importlib.import_module(SIDE_MODULE)
    except ImportError:
        return _not_in_this_build(command)
    if command not in getattr(side, "HERMES_SIDE_COMMANDS", ()):
        return _not_in_this_build(command)
    return await side.run_hermes_side_command(command, args, session_id=session, confirmed=confirmed,
                                              payload=payload)


# ---- /approve and /deny ------------------------------------------------------------

# What /approve's scope word picks on an approval card (Hermes's option ids,
# acp_adapter/permissions.py), what /deny picks, and how the card reads once
# answered (chat.js PERMISSION_ALLOW_SCOPES).
APPROVE_OPTIONS = {"": "allow_once", "once": "allow_once", "session": "allow_session", "always": "allow_always"}
DENY_OPTION = "deny"
_DECIDED = {"allow_once": "Allowed once", "allow_session": "Allowed for this session",
            "allow_always": "Allowed always", DENY_OPTION: "Denied"}
_OPTION_LABELS = {"allow_once": "Allow once", "allow_session": "Allow for this session",
                  "allow_always": "Allow always", DENY_OPTION: "Deny"}
# A card whose options Hermes named otherwise: the ACP kind of the one meant.
_OPTION_KINDS = {"allow_once": "allow_once", DENY_OPTION: "reject_once"}
# `/approve always` asks first (it adds to Hermes's permanent allowlist). Its
# question binds what it showed to its button's token (confirm_payload: the
# chat, the scope and the ids of the cards it listed), and that button allows
# only those cards: never ones a later question, in another tab, showed.

APPROVE_USAGE = "\n".join([
    "## `/approve` — allow what Hermes waits on",
    "",
    "Usage: `/approve [all] [session|always]`",
    "",
    "- `/approve` allows the oldest command Hermes waits on in this chat, once; `all` allows every one.",
    "- `session` stops Hermes asking again for commands like it in this session; `always` adds it to "
    "Hermes's permanent allowlist (asks first).",
])
NOTHING_WAITING = "Nothing is waiting for your approval in this chat."


def _approval_words(args: str) -> tuple[bool, str] | None:
    """(all, scope) from `/approve`'s arguments, in either order; None for
    anything else."""
    every, scope = False, ""
    for word in args.lower().split():
        if word == "all" and not every:
            every = True
        elif word in APPROVE_OPTIONS and word and not scope:
            scope = word
        else:
            return None
    return every, scope


def _card_option(card: dict, option_id: str) -> str:
    """The option of *card* that *option_id* means ("" when it has none):
    that id, or for Allow once and Deny, the option of that kind."""
    ids = [str(option.get("id") or "") for option in card["options"]]
    if option_id in ids:
        return option_id
    kind = _OPTION_KINDS.get(option_id)
    return next((str(option.get("id")) for option in card["options"] if kind and option.get("kind") == kind), "")


def _card_line(card: dict) -> str:
    return f"- {_code(_shorten(card['title'] or 'A tool Hermes wants to run', 120))}"


def _offers(card: dict) -> str:
    names = [str(option.get("name") or option.get("id") or "") for option in card["options"]]
    return ", ".join(name for name in names if name) or "nothing"


def _nothing_waiting(session_id: str, pending_job: str) -> WebChatReply:
    lines = ["## Nothing to answer", "", NOTHING_WAITING]
    questions = sum(1 for card in chat_permissions.open_cards(session_id, pending_job) if card["question"])
    if questions:
        lines.extend(["", f"Hermes asks you {'a question' if questions == 1 else f'{questions} questions'} "
                          "here: answer on its card in the run's panel."])
    return WebChatReply("\n".join(lines))


async def _answer_cards(cards: list[dict], option_id: str) -> tuple[list[dict], list[dict]]:
    """Answer each of *cards* with *option_id* (the broker's resolve, as a
    card's button does: its run's stream then shows the card answered).
    (answered, gone): a card can close as it is answered (it expired, or its
    run ended)."""
    answered, gone = [], []
    for card in cards:
        status = await chat_permissions.permission_broker.resolve(card["id"], _card_option(card, option_id))
        (answered if status == "resolved" else gone).append(card)
    return answered, gone


def _answered_markdown(option_id: str, answered: list[dict], gone: list[dict], not_offered: list[dict],
                       left: int, verb: str) -> str:
    lines = []
    if answered:
        lines += [f"## {_DECIDED[option_id]}", "", *(_card_line(card) for card in answered), ""]
        lines.append("Hermes goes on without it." if option_id == DENY_OPTION else "Hermes goes on with it.")
    else:
        lines += ["## Nothing was answered"]
    if gone:
        lines += ["", "Closed before your answer reached it (it expired, or its run ended):",
                  *(_card_line(card) for card in gone)]
    if not_offered:
        lines += ["", f"Still waiting: Hermes didn't offer “{_OPTION_LABELS[option_id]}” for these:",
                  *(f"{_card_line(card)} (it offers: {_escape(_offers(card))})" for card in not_offered)]
    if left:
        lines += ["", f"{left} more {plural(left, 'waits', 'wait')} here: `/{verb} all` answers every one."]
    return "\n".join(lines)


def _always_asked(payload: dict, chat_key: str) -> frozenset[str] | None:
    """The ids of the cards a pressed `/approve always` button's question
    showed (its token's payload), or None when that payload binds none for
    this chat and scope: such a confirmation asks again."""
    ids = payload.get("cards")
    if payload.get("chat") != chat_key or payload.get("scope") != "allow_always" or not isinstance(ids, tuple):
        return None
    return frozenset(ids) or None


async def _allow_always_asked(cards: list[dict], asked: frozenset[str]) -> WebChatReply:
    """A pressed `/approve always` button: allow always the cards its question
    showed that still wait (*cards*: what waits now), and none other. A card
    that came since waits on; one answered or closed since is skipped."""
    waiting = [card for card in cards if card["id"] in asked]
    if not waiting:
        return WebChatReply("## Nothing was answered\n\nWhat you were asked about isn't waiting any more. "
                            "`/approve always` again asks about what waits now.")
    answered, gone = await _answer_cards(waiting, "allow_always")
    markdown = _answered_markdown("allow_always", answered, gone, [], len(cards) - len(waiting), "approve")
    skipped = len(asked) - len(waiting)
    if skipped:
        markdown += (f"\n\n{skipped} {plural(skipped, 'command')} you were asked about "
                     f"{plural(skipped, 'is', 'are')} no longer waiting (answered or closed since), so "
                     f"{plural(skipped, 'it was', 'they were')} skipped.")
    return WebChatReply(markdown)


async def _approve(args: str, session_id: str, pending_job: str, confirmed: bool, payload: dict) -> WebChatReply:
    """`/approve [all] [session|always]` (Hermes's gateway /approve): allow
    the oldest approval this chat's run waits on, or `all` of them, as the
    card's own Allow button does. A scope the card doesn't offer is refused.
    `always` asks first, and its button then allows only the cards its
    question showed (bound to the button's token: confirm_payload)."""
    words = _approval_words(args)
    if words is None:
        return WebChatReply(APPROVE_USAGE)
    every, scope = words
    option_id = APPROVE_OPTIONS[scope]
    chat_key = confirm_chat(session_id, pending_job)
    cards = chat_permissions.open_approvals(session_id, pending_job)
    asked = _always_asked(payload, chat_key) if confirmed and option_id == "allow_always" else None
    if asked is not None:
        return await _allow_always_asked(cards, asked)
    if not cards:
        return _nothing_waiting(session_id, pending_job)
    chosen = cards if every else cards[:1]
    offered = [card for card in chosen if _card_option(card, option_id)]
    not_offered = [card for card in chosen if card not in offered]
    if not offered:
        card = chosen[0]
        return WebChatReply("\n".join([
            f"## Not allowed: Hermes didn't offer “{_OPTION_LABELS[option_id]}”",
            "",
            _card_line(card),
            "",
            f"Its card offers: {_escape(_offers(card))}. Nothing was answered: `/approve` allows it once.",
        ]))
    if option_id == "allow_always":
        # The cards listed here are all its button can allow (_allow_always_asked).
        return WebChatReply("\n".join([
            "## Allow always?",
            "",
            *(_card_line(card) for card in offered),
            "",
            "Hermes adds the pattern of each to its permanent allowlist (`command_allowlist` in config.yaml): "
            "matching commands then run without asking, in every chat and session, until you remove it.",
        ]), confirm="Allow always", confirm_payload={
            "chat": chat_key, "scope": option_id, "cards": tuple(card["id"] for card in offered)})
    answered, gone = await _answer_cards(offered, option_id)
    return WebChatReply(_answered_markdown(option_id, answered, gone, not_offered, len(cards) - len(chosen),
                                           "approve"))


async def _deny(args: str, session_id: str, pending_job: str) -> WebChatReply:
    """`/deny [all] [reason]`: deny the oldest approval this chat's run waits
    on, or `all` of them, as the card's own Deny does. Hermes's ACP takes the
    decision only, so a reason stays here."""
    first, _, rest = args.strip().partition(" ")
    every = first.lower() == "all"
    reason = rest.strip() if every else args.strip()
    cards = chat_permissions.open_approvals(session_id, pending_job)
    if not cards:
        return _nothing_waiting(session_id, pending_job)
    chosen = cards if every else cards[:1]
    offered = [card for card in chosen if _card_option(card, DENY_OPTION)]
    not_offered = [card for card in chosen if card not in offered]
    answered, gone = await _answer_cards(offered, DENY_OPTION)
    markdown = _answered_markdown(DENY_OPTION, answered, gone, not_offered, len(cards) - len(chosen), "deny")
    if reason and answered:
        markdown += ("\n\nHermes isn't told your reason: web chat's connection to it (ACP) carries only the "
                     "decision. Send it as a message once the run ends, if Hermes should know.")
    return WebChatReply(markdown)


# ---- /copy, /paste, /image, /timestamps: done in the browser -------------------------

COPY_USAGE = "## `/copy` — copy a reply\n\nUsage: `/copy [N]`: Hermes's last reply, or the Nth from the end."


def _nth_last(number: int) -> str:
    if number == 1:
        return "Hermes's last reply"
    if number == 2:
        return "Hermes's reply before last"
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"Hermes's {number}{suffix}-last reply"


def _copy(args: str) -> WebChatReply:
    """`/copy [N]`: the browser copies Hermes's Nth-last reply in the chat
    (chat.js copyHermesReply); the reply's button copies it again where the
    browser wants a click for it."""
    word = args.strip()
    number = chat.list_number(word) if word else 1
    if number is None or number < 1:
        return WebChatReply(COPY_USAGE)
    return WebChatReply(f"## Copy {_nth_last(number)}", {"client": {"copy": number}})


def _paste() -> WebChatReply:
    """`/paste`: the chat box takes a paste (files and images attach, as they
    do pasted there: chat_files.js); a button pastes an image on the
    clipboard where the browser lets the page read it."""
    return WebChatReply("\n".join([
        "## Paste into the chat box",
        "",
        "The cursor is in the chat box: paste with ⌘V (Ctrl+V on Windows and Linux). An image or file you paste "
        "there is attached to your next message.",
    ]), {"client": {"paste": True}})


def _image(args: str) -> WebChatReply:
    """`/image`: the file picker, as Attach opens it. `/image <path>` (a file
    on the machine Hermes runs on) is refused before it gets here
    (hermes_command_catalog WEB_REFUSED_FORMS)."""
    if args.strip():
        return WebChatReply("## `/image <path>` isn't supported in web chat\n\nWeb chat attaches files from your "
                            "browser: `/image` alone opens the file picker.")
    return WebChatReply("\n".join([
        "## Attach an image",
        "",
        "Choose an image (or any file) to go with your next message, as Attach does.",
    ]), {"client": {"pick_file": True}})


TIMESTAMPS_MODES = {"": "toggle", "on": "on", "off": "off", "status": "status"}


def _timestamps(args: str) -> WebChatReply:
    """`/timestamps [on|off|status]` (bare: toggle): each message's time, in
    this browser (chat.js keeps the choice)."""
    mode = TIMESTAMPS_MODES.get(args.strip().lower())
    if mode is None:
        return WebChatReply("## `/timestamps` — message times\n\nUsage: `/timestamps [on|off|status]`; "
                            "bare, it turns them on or off.")
    return WebChatReply("## Message times", {"client": {"timestamps": mode}})


# ---- /history ---------------------------------------------------------------------------

HISTORY_DEFAULT = 10
HISTORY_MAX = 100


def _clock(timestamp: object, today: datetime | None = None) -> str:
    """When a message was stored, as this dashboard's clock reads it: 14:02,
    or Nov 12 14:02 on another day."""
    try:
        when = datetime.fromtimestamp(float(timestamp))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    today = today or datetime.now()
    return when.strftime("%H:%M") if when.date() == today.date() else when.strftime("%b %d %H:%M")


def _exchanges(messages: list[dict]) -> list[dict]:
    """The chat's exchanges: each user message, and the last text Hermes
    answered it with (its final reply; "" for none yet)."""
    exchanges: list[dict] = []
    for message in messages:
        if message["role"] == "user":
            exchanges.append({"user": visible_chat_text(str(message.get("content") or "")),
                              "at": message.get("timestamp"), "reply": ""})
        elif message["role"] == "assistant" and exchanges and str(message.get("content") or "").strip():
            exchanges[-1]["reply"] = str(message["content"])
    return exchanges


def _history_rows(session: str) -> list[dict] | None:
    """The chat's exchanges, None when state.db can't be read. Reads it:
    call it in a worker thread."""
    try:
        return _exchanges(_transcript_rows(session)[1])
    except StateDbUnavailable:
        return None


async def _history(args: str, session: str) -> WebChatReply:
    """`/history [N]`: the chat's last N exchanges (10), numbered from its
    start, with their times: the transcript /save writes (_transcript_rows)."""
    word = args.strip()
    count = chat.list_number(word) if word else HISTORY_DEFAULT
    if count is None or count < 1:
        return WebChatReply("## `/history` — this chat's exchanges\n\nUsage: `/history [N]`: the last N "
                            f"(default {HISTORY_DEFAULT}).")
    if not session:
        return _needs_chat("/history", "lists this chat's Hermes session")
    exchanges = await asyncio.to_thread(_history_rows, session)
    if exchanges is None:
        return WebChatReply("## History unavailable\n\nThe dashboard couldn't read Hermes's sessions just now. "
                            "Try again in a moment.")
    if not exchanges:
        return WebChatReply("## Nothing here yet\n\nHermes hasn't stored any of this chat yet.")
    total = len(exchanges)
    shown = exchanges[-min(count, HISTORY_MAX):]
    if len(shown) < total:
        heading = f"## Last {len(shown)} of {total} exchanges"
    else:
        heading = "## This chat's one exchange" if total == 1 else f"## All {total} exchanges in this chat"
    lines = [heading, ""]
    for number, exchange in enumerate(shown, total - len(shown) + 1):
        when = _clock(exchange["at"])
        said = _escape(_shorten(message_label(exchange["user"]), 160)) or "_(files only)_"
        reply = _escape(_shorten(exchange["reply"], 200)) if exchange["reply"] else "_no reply yet_"
        lines.append(f"{number}. {f'**{when}** ' if when else ''}You: {said}  ")
        lines.append(f"   Hermes: {reply}")
    lines += ["", "Scroll up for the whole of each, or `/save md` for the transcript."]
    return WebChatReply("\n".join(lines))


# ---- /config ------------------------------------------------------------------------------

SET = "[set]"


def _config_view(config: dict) -> dict:
    """config.yaml as /config shows it: every credential the dashboard
    recognises redacted (chat_redaction), and an MCP server's env and
    headers as [set], whatever they hold (their values are credentials more
    often than not). A copy: the cached config is left as it is."""
    shown = redact_sensitive_data(config)
    servers = shown.get("mcp_servers")
    if isinstance(servers, dict):
        for server in servers.values():
            for key in ("env", "headers"):
                if isinstance(server, dict) and isinstance(server.get(key), dict):
                    server[key] = {name: SET for name in server[key]}
    return shown


def _yaml_block(value: object) -> str:
    text = yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=False).rstrip()
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}yaml\n{text}\n{fence}"


def _config_section(config: dict, path: str) -> tuple[bool, object]:
    """(found, value) of a top-level section, or a dotted path into one
    (`model.default`)."""
    value: object = config
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


async def _config(args: str) -> WebChatReply:
    """`/config [section]`: Hermes's config.yaml, read-only, credentials
    hidden (_config_view); a section it doesn't have lists the ones it has."""
    config = _config_view(await asyncio.to_thread(load_config_yaml))
    section = args.strip()
    if not config:
        return WebChatReply("## No configuration\n\nHermes's config.yaml is missing or couldn't be read.")
    if not section:
        return WebChatReply("\n".join([
            "## Hermes configuration",
            "",
            _yaml_block(config),
            "",
            f"Read-only, from config.yaml; credentials show as `{REDACTED}` or `{SET}` (by known patterns: read "
            "before you share it). `/config <section>` shows one section.",
        ]))
    found, value = _config_section(config, section)
    if not found:
        return WebChatReply("\n".join([
            f"## No section {_code(section)}",
            "",
            "config.yaml has these: " + ", ".join(_code(name) for name in config) + ".",
        ]))
    return WebChatReply("\n".join([
        f"## Configuration: {_code(section)}",
        "",
        _yaml_block({section.rsplit('.', 1)[-1]: value}),
        "",
        f"Read-only, from config.yaml; credentials show as `{REDACTED}` or `{SET}`.",
    ]))


# ---- /sessions and /resume ---------------------------------------------------

# Hermes lists and numbers this many (cli_commands_mixin _list_recent_sessions).
RECENT_SESSIONS = 10
_RUN_STATE_WORDS = {"running": "running", "approval": "needs your approval", "queued": "queued"}


def _session_meta(session: dict, *, current: str, run_states: dict) -> str:
    view_only = not session["resumable"] or chat.is_refused_session(session["id"])
    bits = [session["when"], session["source"]]
    if view_only:
        bits.append("view only")
    count = session["message_count"]
    bits.append(f"{count} {plural(count, 'msg')}")
    if session["id"] in run_states:
        bits.append(_RUN_STATE_WORDS.get(run_states[session["id"]], run_states[session["id"]]))
    if session["id"] == current:
        bits.append("this chat")
    return " · ".join(bit for bit in bits if bit)


async def _recent_sessions(current: str) -> tuple[list[dict], dict]:
    sessions = await asyncio.to_thread(list_chat_sessions, RECENT_SESSIONS)
    run_states = chat.session_run_states()
    rows = [
        {"label": session["title"], "session": session["id"],
         "meta": _session_meta(session, current=current, run_states=run_states)}
        for session in sessions
    ]
    return sessions, {"numbered": True, "rows": rows, "empty": "No past sessions yet."}


async def _sessions(args: str, session_id: str, pending_job: str) -> WebChatReply:
    """`/sessions [list|ls|browse]` lists recent chats; `/sessions <target>`
    opens one, as /resume does (Hermes's _handle_sessions_command)."""
    arg = args.strip()
    if arg and arg.lower() not in ("list", "ls", "browse"):
        return await _resume(arg, session_id, pending_job)
    _sessions_list, section = await _recent_sessions(_chat_session(session_id, pending_job))
    return WebChatReply(
        "## Recent sessions",
        {"sections": [section], "after": "Open one here, or with `/resume <number>`, its title or its id. "
                                         "Past sessions lists more."},
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _chat_sessions_sql(alias: str = "s") -> str:
    """The sessions Past sessions shows as a chat, or folds into one (a
    compression segment): not background work (cron, subagent, tool and
    one-shot runs...), not a subagent that kept its parent's source, nothing
    hidden or archived (sessions._conversation_start_sql)."""
    sources = ", ".join(f"'{source}'" for source in NON_CHAT_SOURCES)
    clauses = [f"{alias}.source NOT IN ({sources})", visible_sessions_sql(alias),
               f"NOT ({delegated_session_sql(alias)})"]
    if "archived" in state_db_columns("sessions"):
        clauses.append(f"COALESCE({alias}.archived, 0) = 0")
    return " AND ".join(clauses)


def _session_rows(where: str, params: tuple, limit: int = 1) -> list[dict]:
    return query_state_db(
        f"SELECT s.id, s.title, s.source FROM sessions s WHERE {where} AND {_chat_sessions_sql('s')} "
        f"ORDER BY s.started_at DESC LIMIT {int(limit)}",
        params,
    )


def find_session(target: str) -> dict | None:
    """The session *target* names, as Hermes's /resume finds one
    (hermes_cli/main.py _resolve_session_by_name_or_id): its id, else its
    title, the newest "<title> #N" of its lineage first, then (here) the
    title in any case or the start of an id; followed to the live tip of its
    compression chain, as Past sessions lists it (sessions.conversation_lineage:
    never into a branch, subagent, reset or tool run started from it). Only
    the chats Past sessions shows count. None if none.
    Reads state.db: call it in a worker thread."""
    try:
        rows = _session_rows("s.id = ?", (target,))
        columns = state_db_columns("sessions")
        if not rows and "title" in columns:
            rows = (_session_rows("s.title LIKE ? ESCAPE '\\'", (_escape_like(target) + " #%",))
                    or _session_rows("s.title = ?", (target,)))
            if not rows:
                matches = _session_rows("lower(s.title) = lower(?)", (target,), limit=2)
                rows = matches if len(matches) == 1 else []
        if not rows and len(target) >= 6:
            matches = _session_rows("s.id LIKE ? ESCAPE '\\'", (_escape_like(target) + "%",), limit=2)
            rows = matches if len(matches) == 1 else []
        if not rows:
            return None
        tip = conversation_lineage(rows[0]["id"])[-1]
        if tip != rows[0]["id"]:
            rows = _session_rows("s.id = ?", (tip,)) or rows
    except StateDbUnavailable:
        return None
    return rows[0]


def _same_chat(current: str, session_id: str) -> bool:
    """Whether *session_id* is the chat on screen (*current*), or another
    segment of its compression chain: /resume of its title finds its tip."""
    if not current:
        return False
    if session_id == current:
        return True
    try:
        return session_id in conversation_lineage(current)
    except StateDbUnavailable:
        return False


def _resume_target(args: str) -> str:
    target = args.strip()
    # Hermes's own help shows "/resume <id>": the brackets are copied too.
    if len(target) >= 2 and target[0] + target[-1] in {"<>", "[]", '""', "''"}:
        target = target[1:-1].strip()
    return target


async def _resume(args: str, session_id: str, pending_job: str) -> WebChatReply:
    """`/resume [<number>|<title>|<id>]`: open that chat here (Hermes's
    _handle_resume_command); bare, the recent chats to pick from. One Hermes
    can't continue opens view only, as from Past sessions."""
    current = _chat_session(session_id, pending_job)
    target = _resume_target(args)
    if not target:
        _sessions_list, section = await _recent_sessions(current)
        return WebChatReply(
            "## Resume a chat\n\nUsage: `/resume <number, title or id>`; the number is one of these.",
            {"sections": [section]},
        )
    # A number is one of /sessions' rows; anything else (a digit that isn't
    # ASCII, more digits than such a number has) is a title or an id.
    index = chat.list_number(target)
    if index is not None:
        sessions, _section = await _recent_sessions(current)
        if not 1 <= index <= len(sessions):
            return WebChatReply("\n".join([
                f"## No recent session {index}",
                "",
                f"`/sessions` numbers the {len(sessions)} most recent {plural(len(sessions), 'chat')}.",
            ]))
        session = sessions[index - 1]
        found = {"id": session["id"], "title": session["title"], "source": None,
                 "resumable": session["resumable"], "surface": session["source"]}
    else:
        row = await asyncio.to_thread(find_session, target)
        if row is None:
            return WebChatReply("\n".join([
                f"## No session matches {_code(target)}",
                "",
                "No chat has that title or id. `/sessions` lists the recent ones, Past sessions more.",
            ]))
        found = {"id": row["id"], "title": visible_chat_text(row.get("title") or "") or row["id"],
                 "source": row.get("source"), "resumable": is_resumable(row.get("source")),
                 "surface": session_surface(row.get("source"))}
    sid = found["id"]
    title = _shorten(found["title"], 60)
    if await asyncio.to_thread(_same_chat, current, sid):
        return WebChatReply(f"## Already in that chat\n\n{_code(title)} is the chat on screen.")
    lines = [f"## Opening {_code(title)}", ""]
    if not found["resumable"] or chat.is_refused_session(sid):
        lines.append(f"Hermes can't continue this {found['surface'] or 'chat'} from the dashboard, so it opens "
                     "view only: your next message there starts a new chat.")
    else:
        lines.append("Your next message there continues it.")
    if chat.chat_busy(session_id, pending_job):
        lines.extend(["", "Hermes goes on working in this chat meanwhile: open it again from Past sessions to "
                          "follow the run."])
    return WebChatReply("\n".join(lines), {
        "open_session": sid,
        "sections": [{"rows": [{"label": title, "session": sid, "meta": "opening…"}]}],
    })


# ---- /agents -------------------------------------------------------------------


async def _agents(current: str) -> WebChatReply:
    """`/agents` (`/tasks`): what runs now (Hermes: "Show active agents and
    running tasks"): the turns this dashboard runs or has queued, in every
    chat; Hermes's own running tasks (cron runs, tasks.py); chats a turn runs
    in from another Hermes app. Each links to its chat."""
    from app.services import chat_reads
    from app.services.tasks import load_running_tasks

    turns = chat.chat_turns_in_flight()
    sessions = await asyncio.to_thread(list_chat_sessions, 50)
    titles = {session["id"]: session["title"] for session in sessions}
    tasks, tasks_error = await asyncio.to_thread(load_running_tasks)
    busy_here = {turn["session_id"] for turn in turns} | {turn["listed_as"] for turn in turns}
    elsewhere = await asyncio.to_thread(
        chat_reads.active_elsewhere,
        [session["id"] for session in sessions if session["resumable"] and session["id"] not in busy_here],
    )
    now = time.time()

    by_chat: dict[str, list[dict]] = {}
    for turn in turns:
        by_chat.setdefault(turn["listed_as"] or f"job:{turn['job_id']}", []).append(turn)
    chat_rows = []
    for key, chat_turns in by_chat.items():
        running = next((turn for turn in chat_turns if turn["state"] != "waiting"), None)
        waiting = sum(1 for turn in chat_turns if turn["state"] == "waiting")
        first = running or chat_turns[0]
        session = first["listed_as"]
        bits = []
        if running is not None:
            started = running.get("started_at")
            word = "needs your approval" if running["state"] == "approval" else "running"
            bits.append(f"{word} {_elapsed(now - started)}" if started else word)
            bits.append(f"“{_shorten(message_label(running['visible_text']), 60)}”")
        if waiting:
            bits.append(f"{waiting} queued")
        if not session:
            bits.append("a new chat, still starting")
        if current and current in {session, *(turn["session_id"] for turn in chat_turns)}:
            bits.append("this chat")
        chat_rows.append({
            "label": titles.get(session) or _shorten(message_label(first["visible_text"]), 50) or "New chat",
            "session": session,
            "meta": " · ".join(bits),
        })
    task_rows = [
        {"label": task["name"], "session": task["id"], "meta": f"cron run, running {_elapsed(task['elapsed_s'])}"}
        for task in tasks
    ]
    other_rows = [
        {"label": session["title"], "session": session["id"], "meta": f"{session['source']} · running there"}
        for session in sessions if session["id"] in elsewhere
    ]
    if not (chat_rows or task_rows or other_rows or tasks_error):
        return WebChatReply("## Nothing is running\n\nNo chat turns run or wait in this dashboard, and Hermes "
                            "has no running tasks.")
    sections = [
        {"title": f"Chats here ({len(chat_rows)})", "rows": chat_rows,
         "empty": "No chat turns run or wait in this dashboard."},
        {"title": f"Hermes's running tasks ({len(task_rows)})", "rows": task_rows,
         "empty": f"Couldn't read Hermes's running tasks: {tasks_error}" if tasks_error else "None."},
    ]
    if other_rows:
        sections.append({"title": f"In other Hermes apps ({len(other_rows)})", "rows": other_rows})
    return WebChatReply("## Running now", {
        "sections": sections,
        "after": "A cron run opens view only. The running-jobs panel below the chat shows recent failures too.",
    })


# ---- /bg -------------------------------------------------------------------------

# How long /bg waits for its new chat's session, to link to it (Hermes sets
# one up in about a second); past it, Past sessions shows the chat.
BG_SESSION_WAIT_S = 10.0
BG_SESSION_POLL_S = 0.05


async def _job_session(job_id: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while True:
        job = chat.get_job(job_id)
        if job is None:
            return ""
        if job.get("session_id") or job.get("done") or time.monotonic() >= deadline:
            return job.get("session_id") or ""
        await asyncio.sleep(BG_SESSION_POLL_S)


async def _bg(args: str) -> WebChatReply:
    """`/bg <prompt>`: run the prompt in a new chat of its own (Hermes: "a
    separate background session"), and say where it is; the chat it was sent
    from is left as it is."""
    prompt = args.strip()
    if not prompt:
        return WebChatReply("## `/bg` needs a prompt\n\nUsage: `/bg <prompt>`. Nothing was sent to Hermes.")
    if prompt.startswith("/"):
        return WebChatReply("\n".join([
            "## `/bg` can't send a slash command",
            "",
            "A background prompt goes to Hermes as the first message of a new chat, and Hermes runs a message "
            "that starts with `/` as that command there. Send slash commands on their own; to send text that "
            "starts with `/`, put a word before it.",
            "",
            "Nothing was sent to Hermes.",
        ]))
    job_id = chat.start_chat_job(prompt, None, visible_text=prompt)
    session = await _job_session(job_id, BG_SESSION_WAIT_S)
    job = chat.get_job(job_id) or {}
    if job.get("error") and not session:
        return WebChatReply(f"## `/bg` didn't start\n\n{_escape(job['error'])}")
    lines = [
        "## Running in a new chat",
        "",
        "Hermes runs this prompt in a chat of its own, without this chat's context; this chat is left as it is:",
        "",
        f"> {_escape(_shorten(prompt, 200))}",
    ]
    if not session:
        lines.extend(["", "It shows under Past sessions once Hermes has set it up, with a dot while it runs."])
        return WebChatReply("\n".join(lines))
    return WebChatReply("\n".join(lines), {
        "sections": [{"rows": [{"label": _shorten(prompt, 50), "session": session,
                                "meta": "open it to follow the run"}]}],
        "after": "Past sessions lists it too, with a dot while it runs.",
    })


# ---- /branch ----------------------------------------------------------------------


def parse_branch_args(raw: str) -> tuple[bool, str]:
    """`(stay_here, title)` from the text after /branch: only a leading --here
    is a flag (Hermes's gateway/slash_commands_branch_thread.py). Web chat
    always opens the branch here."""
    text = (raw or "").strip()
    head, _, rest = text.partition(" ")
    if head.lower() == "--here":
        return True, rest.strip()
    return False, text


def _session_title(session_id: str) -> str:
    try:
        rows = query_state_db("SELECT title FROM sessions WHERE id = ? LIMIT 1", (session_id,))
    except Exception:  # only the reply's wording depends on it
        return ""
    return str(rows[0].get("title") or "") if rows else ""


async def _branch(args: str, session_id: str, pending_job: str) -> WebChatReply:
    """`/branch [--here] [name]` (`/fork`): fork this chat's session over ACP
    session/fork (chat.fork_chat_session) and open the fork here, named
    *name* if given (Hermes's default: the next title in the chat's lineage,
    "<title> #2"). Hermes branches only between turns."""
    _here, name = parse_branch_args(args)
    if chat.chat_busy(session_id, pending_job):
        return WebChatReply(busy=True)
    session = _chat_session(session_id, pending_job)
    if not session:
        return _needs_chat("/branch", "forks this chat's Hermes session")
    try:
        result = await chat.fork_chat_session(session, name)
    except chat.ForkRefused as refused:
        if str(refused) == "busy":
            return WebChatReply(busy=True)
        return WebChatReply(f"## Chat not branched\n\n{_escape(refused)}\n\nNothing was changed.")
    child = result["session_id"]
    title = visible_chat_text(await asyncio.to_thread(_session_title, child)) or name
    lines = [
        f"## Branched this chat{f' as {_code(title)}' if title else ''}",
        "",
        "The branch is a new session with this chat's history so far; it opens now. This chat stays under "
        "Past sessions, as it was.",
    ]
    if result["titled"] is False:
        lines.extend(["", f"Hermes didn't name it {_code(name)} (another session may have that name). "
                          "Name it with `/title <name>` there."])
    return WebChatReply("\n".join(lines), {
        "open_session": child,
        "sections": [{"rows": [
            {"label": _shorten(title or "The branch", 60), "session": child, "meta": "the branch, opening…"},
            {"label": "This chat", "session": session, "meta": "the original"},
        ]}],
    })


# ---- /save ----------------------------------------------------------------------------

# Hermes's /save formats and the words it takes for them
# (hermes_cli/session_export.py _SAVE_FORMAT_ALIASES).
SAVE_FORMATS = {"json": "json", "snapshot": "json", "md": "md", "markdown": "md", "html": "html"}
SAVE_MEDIA_TYPES = {"json": "application/json", "md": "text/markdown; charset=utf-8",
                    "html": "text/html; charset=utf-8"}
_SAVE_LABELS = {"json": "JSON", "md": "Markdown", "html": "HTML"}
# A chat longer than this is saved without its oldest messages.
SAVE_MAX_MESSAGES = 20000
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]+")

SAVE_USAGE = "\n".join([
    "## `/save` — download this chat",
    "",
    "Usage: `/save <format> [filename] [redact]`",
    "",
    "- `json` — the session and its messages as Hermes stored them",
    "- `md` — a readable Markdown transcript",
    "- `html` — a standalone page of that transcript",
    "",
    "`filename` names the download (default `hermes_session_<id>.<format>`). `redact` replaces the API keys, "
    f"tokens, passwords and private keys the dashboard recognises with `{REDACTED}` first; it goes by known "
    "patterns and can miss a secret, so read the file through before you share it. For example `/save md`, "
    "`/save html notes.html redact`.",
])
# The words that ask for a redacted download, anywhere after the format.
_REDACT_WORDS = frozenset({"redact", "--redact"})


def save_filename(session_id: str, fmt: str, filename: str = "") -> str:
    """The download's name: *filename* as a plain file name (no folders: the
    browser saves it where it saves downloads), with the format's extension
    if it has none; else Hermes's default_save_filename."""
    name = re.split(r"[\\/]", filename or "")[-1]
    name = _FILENAME_UNSAFE.sub("_", name).strip(" .")[:120]
    if not name:
        safe_id = "".join(ch for ch in session_id if ch.isalnum() or ch in "-_") or "session"
        return f"hermes_session_{safe_id}.{fmt}"
    # An extension is the last word's ("my notes.md"), not a dot earlier in the name ("v1.2 notes").
    return name if "." in name.rsplit(" ", 1)[-1] else f"{name}.{fmt}"


def _save_link(session_id: str, fmt: str, name: str, redact: bool) -> str:
    query = {"format": fmt, "filename": name, **({"redact": "1"} if redact else {})}
    return f"/chat/sessions/{quote(session_id, safe='')}/save?{urlencode(query)}"


def _save_count(session_id: str, fmt: str) -> int | None:
    """How many messages /save writes for the chat in *fmt*, None if state.db
    has no such session (export_rows)."""
    try:
        exported = export_rows(session_id, fmt)
    except StateDbUnavailable:
        return None
    return len(exported[1]) if exported is not None else None


async def _save(args: str, session_id: str, pending_job: str) -> WebChatReply:
    """`/save <json|md|html> [filename] [redact]` (Hermes's save_conversation):
    the chat's session, as Hermes stored it, downloads from the dashboard.
    `redact` (or `--redact`) counts wherever it stands and is never part of
    the file's name; the other words after the format are the name."""
    words = args.split()
    parts = [word for word in words if word.lower() not in _REDACT_WORDS]
    redact = len(parts) != len(words)
    if not parts:
        return WebChatReply(SAVE_USAGE)
    fmt = SAVE_FORMATS.get(parts[0].lower())
    if fmt is None:
        return WebChatReply(f"Unknown format {_code(parts[0])} — expected one of: json, md, html.\n\n{SAVE_USAGE}")
    session = _chat_session(session_id, pending_job)
    if not session:
        return _needs_chat("/save", "downloads this chat's Hermes session")
    count = await asyncio.to_thread(_save_count, session, fmt)
    if not count:
        return WebChatReply("## Nothing to save yet\n\nHermes hasn't stored any of this chat yet. Try again once "
                            "it has answered.")
    name = save_filename(session, fmt, " ".join(parts[1:]))
    lines = [
        f"## Saving this chat as {_SAVE_LABELS[fmt]}",
        "",
        f"{count} {plural(count, 'message')}, "
        + ("as Hermes stored them" if fmt == "json" else "as the chat shows them")
        + (", with the API keys, tokens, passwords and private keys the dashboard recognises replaced by "
           f"`{REDACTED}`" if redact else "")
        + f". Your browser downloads {_code(name)}; the button downloads it again.",
    ]
    if redact:
        lines.extend(["", "Redaction goes by known patterns and can miss a secret: read the file through before "
                          "you share it."])
    if chat.chat_busy(session_id, pending_job):
        lines.extend(["", "The run in progress isn't in it until it ends: `/save` again then."])
    return WebChatReply("\n".join(lines), {"download": {"href": _save_link(session, fmt, name, redact), "name": name}})


def _iso(value: object) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _json_cell(value: object):
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return value


def _fenced(text: str) -> str:
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}text\n{text}\n{fence}"


def _tool_names(tool_calls: object) -> list[str]:
    calls = tool_calls if isinstance(tool_calls, list) else []
    return [str((call.get("function") or {}).get("name") or call.get("name") or "tool")
            for call in calls if isinstance(call, dict)]


def _markdown_export(session: dict, messages: list[dict]) -> str:
    """Hermes's Markdown transcript of one session (session_export.py
    render_sessions_export): its metadata, then each message under its role."""
    heading = " ".join(str(session.get("title") or "").split()) or session["id"]
    lines = [f"# Session: {heading}", f"- Session ID: `{session['id']}`"]
    for key, label in (("source", "Source"), ("model", "Model")):
        if session.get(key):
            lines.append(f"- {label}: `{session[key]}`")
    if session.get("title"):
        lines.append(f"- Title: {heading}")
    if _iso(session.get("started_at")):
        lines.append(f"- Started: {_iso(session.get('started_at'))}")
    lines.extend([f"- Messages: {len(messages)}", ""])
    if not messages:
        lines.append("_No messages found._")
    for message in messages:
        role = message["role"]
        when = _iso(message.get("timestamp"))
        suffix = f" - {when}" if when else ""
        text = str(message.get("content") or "")
        if role == "tool":
            name = str(message.get("tool_name") or "tool")
            lines.extend([f"## Tool: {name}{suffix}", "", f"<details><summary>{html_lib.escape(name)}</summary>",
                          "", _fenced(text), "", "</details>", ""])
            continue
        if role == "user":
            text = visible_chat_text(text)
        if not text.strip() and role == "assistant":
            names = _tool_names(message.get("tool_calls"))
            text = f"_Tool calls: {', '.join(f'`{n}`' for n in names)}_" if names else ""
        lines.extend([f"## {'User' if role == 'user' else 'Assistant'}{suffix}", "", text, ""])
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


_HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font: 15px/1.55 system-ui, sans-serif; margin: 0; background: #fff; color: #1d1d1f; }}
main {{ max-width: 860px; margin: 0 auto; padding: 24px 16px 48px; }}
h1 {{ font-size: 1.5rem; }} h2 {{ font-size: 1.05rem; margin-top: 2rem; border-top: 1px solid #ddd; padding-top: 1rem; }}
pre {{ white-space: pre-wrap; word-break: break-word; background: #f5f5f7; padding: 10px; border-radius: 6px; }}
code {{ font-family: ui-monospace, monospace; font-size: 0.9em; }}
.copy-box-toolbar {{ display: none; }}
table {{ border-collapse: collapse; }} td, th {{ border: 1px solid #ddd; padding: 4px 8px; }}
@media (prefers-color-scheme: dark) {{
  body {{ background: #161617; color: #e8e8ed; }} pre {{ background: #232325; }} h2 {{ border-color: #333; }}
}}
</style>
</head>
<body><main>
{body}
</main></body>
</html>
"""


def _chat_meta(session_id: str, lineage: list[str]) -> dict | None:
    """The saved chat's metadata: its title and model as Past sessions shows
    them (the live tip's, the title else the first segment's), when it
    started, and the sessions it spans; None when state.db has no
    *session_id*."""
    rows = {
        row["id"]: row for row in query_state_db(
            f"SELECT * FROM sessions WHERE id IN ({','.join('?' for _ in lineage)})", tuple(lineage)
        )
    }
    if session_id not in rows:
        return None
    root, tip = rows.get(lineage[0], rows[session_id]), rows.get(lineage[-1], rows[session_id])
    meta = {"id": session_id}
    for key, row in (("title", tip), ("source", tip), ("model", tip), ("started_at", root), ("ended_at", tip)):
        if key in row:
            meta[key] = row[key]
    if not meta.get("title") and root.get("title"):
        meta["title"] = root["title"]
    if len(lineage) > 1:
        meta["lineage_session_ids"] = list(lineage)
    return meta


def _transcript_rows(session_id: str) -> tuple[list[str], list[dict]]:
    """(the chat's sessions, its messages) as its history shows them
    (sessions.get_session_messages): every segment of its compression chain,
    the turns in-place compaction archived, none it rewound; no compaction
    summary, event or gateway note; a /steer as the user's words."""
    lineage, rows = _read_display_rows(session_id, SAVE_MAX_MESSAGES, None)
    messages = []
    for row in _shown_rows(rows):
        if row["role"] == "steer":
            messages.append({"role": "user", "content": row["text"]})
        elif row["role"] in ("user", "assistant", "tool"):
            messages.append(row)
    return lineage, messages


def _snapshot_rows(session_id: str) -> tuple[list[str], list[dict]]:
    """(the chat's sessions, its messages) as Hermes's /save json snapshot
    keeps them (session_export.load_save_snapshot, drop_undone_rows): every
    stored row that is live or compaction-archived, in storage order, with
    its active and compacted flags (and the summary flag), so an import
    keeps the archived turns archived. A rewound row (/undo) stays out."""
    columns = state_db_columns("messages")
    flags = "".join(f", {column}" for column in ("active", "compacted", "_compressed_summary") if column in columns)
    if {"active", "compacted"} <= columns:
        kept = "(active = 1 OR compacted = 1)"
    else:
        kept = "active = 1" if "active" in columns else "1"

    def read(conn):
        lineage = conversation_lineage(session_id, conn)
        marks = ",".join("?" for _ in lineage)
        rows = conn.execute(
            f"""SELECT id, session_id, role, content, tool_calls, tool_call_id, tool_name, timestamp{flags}
                FROM messages WHERE session_id IN ({marks}) AND role IN ('user', 'assistant', 'tool') AND {kept}
                ORDER BY id DESC LIMIT ?""",
            (*lineage, SAVE_MAX_MESSAGES),
        ).fetchall()
        return lineage, [dict(row) for row in reversed(rows)]

    return read_state_db(read)


def export_rows(session_id: str, fmt: str) -> tuple[dict, list[dict]] | None:
    """(the chat's metadata, its messages) as /save writes them in *fmt*, or
    None when state.db has no such session. The chat is the whole
    conversation its history shows, every segment of its compression chain
    (sessions.conversation_lineage): md and html are that transcript
    (_transcript_rows), json Hermes's snapshot of it (_snapshot_rows). A
    chat longer than SAVE_MAX_MESSAGES is saved without its oldest messages.
    Reads state.db: call it in a worker thread. Raises StateDbUnavailable."""
    lineage, messages = _snapshot_rows(session_id) if fmt == "json" else _transcript_rows(session_id)
    meta = _chat_meta(session_id, lineage)
    if meta is None:
        return None
    messages = [{**message, "tool_calls": _json_cell(message.get("tool_calls"))} for message in messages]
    return meta, messages


def export_session(session_id: str, fmt: str, redact: bool = False) -> tuple[str, str] | None:
    """The chat as a /save download: (its text, its media type), or None when
    state.db has no such session (export_rows). Reads state.db: call it in a
    worker thread.

    With *redact*, every field of the session and of each message is scrubbed
    before any format is written (chat_redaction.redact_sensitive_data): text
    by its shape, and data by its keys too. So the title, a message's
    content (a tool result's JSON is read, scrubbed and written back as JSON,
    through JSON nested in it), a tool's name, and a tool call's name and
    arguments, stored as JSON text or as an object. It goes by pattern: a
    secret in a shape it doesn't know stays."""
    from app.markdown import render_markdown

    try:
        exported = export_rows(session_id, fmt)
    except StateDbUnavailable:
        return None
    if exported is None:
        return None
    session, messages = exported
    if redact:
        session = redact_sensitive_data(session)
        messages = redact_sensitive_data(messages)
    if fmt == "json":
        payload = {**session, "message_count": len(messages), "messages": messages,
                   "exported_by": "Hermes OS Dashboard (/save)"}
        return json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n", SAVE_MEDIA_TYPES["json"]
    markdown = _markdown_export(session, messages)
    if fmt == "md":
        return markdown, SAVE_MEDIA_TYPES["md"]
    title = html_lib.escape(" ".join(str(session.get("title") or "").split()) or session_id)
    return _HTML_PAGE.format(title=title, body=render_markdown(markdown)), SAVE_MEDIA_TYPES["html"]
