"""Hermes commands web chat does through Hermes on this machine (PR C).

Hermes v0.23's gateway refuses these for an app attached to a session, or
does them only in its own CLI. Web chat does them itself, with Hermes's
meaning, through Hermes's own code: a gateway RPC or plugin command run by
scripts/hermes_helper.py under Hermes's Python (hermes_runtime.run_helper),
or the `hermes` CLI (hermes_cli.run_hermes / start_hermes):

- /btw <question>  a side question (gateway RPC prompt.btw): answered from a
  snapshot of the chat with tools off, never a turn, never in the transcript.
  The answer arrives later: the reply polls /chat/btw/<id> (routers/chat_btw.py).
- /reload-skills (skills.reload), /reload-mcp (reload.mcp, asks first)
- /disk-cleanup [status|dry-run|help|track|forget|quick|deep]  the disk-cleanup
  plugin's command (quick and deep delete files: they ask first)
- /restart  `hermes gateway restart` (asks first), then "Restart anyway"
- /rollback [N] [--all]  the gateway's checkpoints (rollback.list / .restore)
- /update  `hermes update --check` and `--plan`; confirmed, `hermes update --yes`
- /export [profile]  a profile archive (`hermes profile export`), downloaded
- /plugins  `hermes plugins list`

web_chat_commands.run_web_chat_command dispatches every name in
HERMES_SIDE_COMMANDS here. A reply with `confirm` asks first: the router
shows a button with that label, and calls again with confirmed=True once it
is pressed, and with the reply's confirm_payload as the handler's `payload`
(what the question showed). Called on the event loop; the CLI runs in worker
threads.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app import config, hermes_cli
from app.db import StateDbUnavailable
from app.deps import plural
from app.services import chat, chat_reads, hermes_runtime, platforms, version
from app.services import chat_files, disk_space
from app.services.web_chat_commands import WebChatReply, _code, _escape, _needs_chat

logger = logging.getLogger(__name__)

HERMES_SIDE_COMMANDS = frozenset({
    "/btw", "/reload-mcp", "/reload-skills", "/disk-cleanup", "/restart", "/rollback", "/update", "/export",
    "/plugins",
})
# A session id as Hermes makes them; anything else is never passed on.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _fence(text: str, info: str = "text") -> str:
    """*text* as a fenced block that no backtick run inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{info}\n{text}\n{fence}"


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", hermes_cli.without_restart_notices(text or "")).strip()


def _names(items) -> list[str]:
    """Names out of a list of names or of {"name": ...} rows."""
    names = []
    for item in items or []:
        name = item.get("name") if isinstance(item, dict) else item
        if name:
            names.append(str(name))
    return names


def _code_list(names: list[str], limit: int = 12) -> str:
    shown = ", ".join(_code(name) for name in names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


# ---- what the helper's failures mean -------------------------------------------------------

# Hermes's own refusals (RuntimeStoreError reasons), in plain words.
_REFUSALS = {
    "not_found": "Hermes has no such chat open: it may have been deleted, or it moved on to a new session.",
    "permission_denied": "Hermes refused: it doesn't let the dashboard do that in this chat.",
    "profile_mismatch": "Hermes refused: this chat belongs to another Hermes profile.",
    "invalid_params": "Hermes couldn't read the request (an empty or malformed question, say).",
    "runtime_draining": "Hermes is restarting or updating. Try again in a minute.",
    "session_busy": "Hermes is working in this chat. Try again once the turn ends.",
}


def _failure_text(result: dict) -> str:
    """One plain sentence for a helper answer that isn't ok."""
    code = str(result.get("error") or "failed")
    message = " ".join(str(result.get("message") or "").split())[:300]
    if code == "rpc_refused":
        reason = str(result.get("reason") or message)
        return _REFUSALS.get(reason, f"Hermes refused it ({_code(reason)}).")
    if code == "no_gateway":
        return "Hermes's gateway isn't running, so there was nothing to ask. It starts with your next chat message."
    if code == "gateway_unreachable":
        return f"The dashboard couldn't reach Hermes's gateway: {_escape(message)}"
    if code == "timeout":
        return "Hermes didn't answer in time."
    if code == "unknown_method":
        return "This Hermes doesn't offer that: update Hermes to use it here."
    if code == "hermes_api_mismatch":
        return f"This Hermes's code isn't what the dashboard expects ({_escape(message)})."
    if code == "plugin_missing":
        return f"Hermes has no such plugin command enabled ({_escape(message)})."
    if code == "side_failed":
        return f"Hermes couldn't answer: {_escape(message)}"
    return _escape(message) or "It failed."


def _failed(title: str, result: dict) -> WebChatReply:
    return WebChatReply(f"## {title}\n\n{_failure_text(result)}\n\nNothing was changed.")


def _session(session_id: str) -> str:
    return session_id if _SESSION_ID_RE.fullmatch(session_id or "") else ""


# ---- /btw ----------------------------------------------------------------------------------

# How long Hermes gets to answer a side question, and how long an answer
# (or why there is none) stays for the chat's poll to fetch.
BTW_TIMEOUT_S = 200
BTW_KEEP_S = 600
# Side questions asked at once; another waits for one of them to end.
BTW_MAX_RUNNING = 4
BTW_MAX_CHARS = 20000
BTW_USAGE = "\n".join([
    "## `/btw` — a side question",
    "",
    "Usage: `/btw <question>`",
    "",
    "Hermes answers from a snapshot of this chat with its tools turned off, even while a turn runs. The "
    "question and answer aren't kept: they're not a turn, and they're not in the chat's history.",
])


@dataclass
class SideQuestion:
    id: str
    question: str
    session_id: str
    started: float
    task: asyncio.Task | None = field(default=None, repr=False)
    result: dict | None = None
    ended: float | None = None


_side_questions: dict[str, SideQuestion] = {}


def _prune_side_questions(now: float) -> None:
    """Forget answers older than BTW_KEEP_S, and give up on a question past
    its time (the helper is killed with its task)."""
    for key, entry in list(_side_questions.items()):
        if entry.ended is None and now - entry.started > BTW_TIMEOUT_S + 90:
            if entry.task is not None:
                entry.task.cancel()
            entry.result, entry.ended = {"ok": False, "error": "timeout"}, now
        if entry.ended is not None and now - entry.ended > BTW_KEEP_S:
            _side_questions.pop(key, None)


async def _ask_side_question(entry: SideQuestion) -> None:
    try:
        result = await hermes_runtime.run_helper(
            "gateway-rpc",
            [entry.session_id, "prompt.btw", "--text-stdin", f"--timeout={BTW_TIMEOUT_S}"],
            timeout=BTW_TIMEOUT_S + 60, stdin_text=entry.question,
        )
    except asyncio.CancelledError:
        entry.result = entry.result or {"ok": False, "error": "timeout"}
        entry.ended = entry.ended or time.time()
        raise
    except Exception as exc:  # a side question never takes the chat down with it
        logger.warning("/btw failed: %s", exc, exc_info=True)
        result = {"ok": False, "error": "failed", "message": f"{type(exc).__name__}: {exc}"}
    entry.result, entry.ended = result, time.time()


def side_question(btw_id: str) -> SideQuestion | None:
    """The side question the poll asks about, while it is kept."""
    _prune_side_questions(time.time())
    return _side_questions.get(btw_id)


def side_answer(entry: SideQuestion) -> tuple[str, str]:
    """(Hermes's answer, "") or ("", why there is none), both Markdown, for
    an ended side question."""
    result = entry.result or {}
    if result.get("ok"):
        return str(result.get("text") or "").strip() or "_Hermes gave an empty answer._", ""
    if result.get("error") == "timeout":
        return "", (f"Hermes didn't answer the side question within {BTW_TIMEOUT_S} seconds. It may still finish "
                    "on Hermes's side, but the dashboard stopped waiting.")
    return "", _failure_text(result)


async def _btw(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    question = args.replace("\x00", "").strip()
    if not question:
        return WebChatReply(BTW_USAGE)
    if len(question) > BTW_MAX_CHARS:
        return WebChatReply(f"## Side question too long\n\nKeep a side question under {BTW_MAX_CHARS:,} characters.")
    session = _session(session_id)
    if not session:
        return _needs_chat("/btw", "asks Hermes about this chat's conversation")
    now = time.time()
    _prune_side_questions(now)
    if sum(1 for entry in _side_questions.values() if entry.ended is None) >= BTW_MAX_RUNNING:
        return WebChatReply(f"## Too many side questions\n\n{BTW_MAX_RUNNING} are still waiting for Hermes. Ask "
                            "again once one of them has answered.")
    entry = SideQuestion(id=secrets.token_urlsafe(12), question=question, session_id=session, started=now)
    _side_questions[entry.id] = entry
    entry.task = asyncio.get_running_loop().create_task(_ask_side_question(entry), name=f"btw:{entry.id}")
    return WebChatReply(
        "\n".join([
            "## Side question",
            "",
            "Hermes answers from a snapshot of this chat with its tools turned off. The answer shows here when "
            "it's ready; it isn't kept in this chat (not a turn, not in the history).",
        ]),
        view={"poll": f"/chat/btw/{entry.id}"},
    )


# ---- /reload-skills and /reload-mcp ---------------------------------------------------------


async def _reload_skills(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    session = _session(session_id)
    if not session:
        return _needs_chat("/reload-skills", "reloads skills through this chat's Hermes session")
    result = await hermes_runtime.run_helper("gateway-rpc", [session, "skills.reload"], timeout=120)
    if not result.get("ok"):
        return _failed("Skills not reloaded", result)
    answer = (result.get("result") or {}).get("result") or {}
    added, removed = _names(answer.get("added")), _names(answer.get("removed"))
    try:
        total = int(answer.get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    lines = ["## Skills reloaded", ""]
    if added:
        lines.append(f"Added: {_code_list(added)}.")
    if removed:
        lines.append(f"Removed: {_code_list(removed)}.")
    if not added and not removed:
        lines.append("No new skills detected.")
    lines.extend(["", f"{total} {plural(total, 'skill')} available."])
    return WebChatReply("\n".join(lines))


MCP_RELOAD_CONFIRM = "\n".join([
    "## Reload MCP servers?",
    "",
    "Hermes brings its MCP servers in step with its config: new ones connect, removed ones disconnect. That "
    "refreshes every chat of this Hermes profile, not just this one, and starts their prompt cache over, so "
    "the next message in each costs more. This chat's tools change from its next turn.",
])


def _server_names(value) -> list[str]:
    if isinstance(value, dict):
        return [str(name) for name in value]
    return _names(value) if isinstance(value, list) else []


async def _reload_mcp(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    session = _session(session_id)
    if not session:
        return _needs_chat("/reload-mcp", "reloads MCP servers through this chat's Hermes session")
    if not confirmed:
        return WebChatReply(MCP_RELOAD_CONFIRM, confirm="Reload MCP servers")
    result = await hermes_runtime.run_helper(
        "gateway-rpc", [session, "reload.mcp", "--confirm", "--timeout=120"], timeout=180,
    )
    if not result.get("ok"):
        if result.get("reason") == "mcp_servers_unavailable":
            detail = (result.get("data") or {}).get("detail") or result.get("message") or ""
            return WebChatReply("## MCP servers not reloaded\n\nNothing changed: the servers in Hermes's config "
                                f"didn't connect ({_escape(detail)}).")
        return _failed("MCP servers not reloaded", result)
    answer = result.get("result") or {}
    lines = ["## MCP servers reloaded", "", _escape(answer.get("message") or "Hermes reconciled its MCP servers.")]
    servers = _server_names(answer.get("session_servers"))
    if servers:
        lines.extend(["", f"This chat's servers: {_code_list(servers)}."])
    unavailable = _names(answer.get("unavailable"))
    if unavailable:
        lines.extend(["", f"Didn't connect: {_code_list(unavailable)}."])
    return WebChatReply("\n".join(lines))


# ---- /disk-cleanup -------------------------------------------------------------------------

# The plugin's subcommands that delete files (plugins/disk-cleanup/__init__.py).
DISK_CLEANUP_DELETES = {
    "quick": "deletes the temporary and test files Hermes has tracked (in its home and `/tmp/hermes-*`) that "
             "are safe to remove",
    "deep": "runs the quick cleanup, then lists the bigger items that need a decision (those are only listed)",
}


async def _disk_cleanup(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    words = args.split()
    sub = words[0].lower() if words else "help"
    if sub in DISK_CLEANUP_DELETES and not confirmed:
        return WebChatReply("\n".join([
            f"## Run `/disk-cleanup {sub}`?",
            "",
            f"This {DISK_CLEANUP_DELETES[sub]}. Deleted files can't be brought back: `/disk-cleanup dry-run` "
            "shows what would go first.",
        ]), confirm=f"Run disk cleanup ({sub})")
    result = await hermes_runtime.run_helper("plugin-command", ["disk-cleanup", "--args-stdin"], timeout=300,
                                             stdin_text=" ".join(words))
    if not result.get("ok"):
        if result.get("error") == "plugin_missing":
            return WebChatReply("## `/disk-cleanup` isn't on\n\nHermes's disk-cleanup plugin isn't enabled here: "
                                "turn it on with `hermes plugins enable disk-cleanup` in a terminal.")
        return _failed(f"`/disk-cleanup {sub}` failed", result)
    output = _plain(str(result.get("output") or "")) or "(no output)"
    return WebChatReply(f"## `/disk-cleanup {_escape(sub)}`\n\n{_fence(output)}")


# ---- /restart ------------------------------------------------------------------------------

RESTART_CONFIRM = "\n".join([
    "## Restart Hermes's gateway?",
    "",
    "The gateway runs every chat, cron job and platform connection. Hermes refuses while anything is live and "
    "says what; you can then restart anyway. Chats reconnect on their next message.",
])


def _forced_binding(refusal: dict) -> dict:
    """What a "Restart anyway" question binds to its button: that it forces,
    and the refusal it showed (its id as recorded, its count, the work it
    named), so a refusal recorded since is a new question, and
    platforms.restart_anyway forces only while nothing else is live."""
    return {"forced": True, "refusal": refusal.get("id"), "count": int(refusal.get("count") or 0),
            "work": tuple(str(item) for item in refusal.get("work") or [])}


def _refusal_reply(refusal: dict, *, again: bool) -> WebChatReply:
    binding = _forced_binding(refusal)
    count, work = binding["count"], binding["work"]
    lines = [
        "## Hermes didn't restart" if again else "## Restart anyway?",
        "",
        f"Hermes's gateway has {count} live {plural(count, 'session')} it won't interrupt without asking:",
        "",
    ]
    lines.extend(f"- {_escape(item)}" for item in work[:platforms.REFUSAL_WORK_SHOWN])
    if len(work) > platforms.REFUSAL_WORK_SHOWN:
        lines.append(f"- and {len(work) - platforms.REFUSAL_WORK_SHOWN} more")
    lines.extend([
        "",
        "Restart anyway: Hermes lets running turns finish first (up to 30 minutes), then restarts. If anything "
        "it didn't name here is live when you press it, nothing is interrupted and you're asked again. The offer "
        f"stands for {platforms.REFUSAL_TTL_S // 60} minutes.",
    ])
    if platforms.unnamed_work(refusal):
        # Asked again while that work is live (platforms.restart_anyway).
        lines.extend(["", "Hermes doesn't name some of this work, so the dashboard can't confirm it's the same when "
                          "you press Restart anyway, and asks again rather than interrupt it. `hermes gateway restart "
                          "--yes` in a terminal restarts regardless."])
    return WebChatReply("\n".join(lines), confirm="Restart anyway", confirm_payload=binding)


def _restart_outcome(error: str | None) -> WebChatReply:
    if error is None:
        if platforms.gateway_restart_request_age() is not None:
            forced = platforms.gateway_restart_forced
            return WebChatReply("## Restart requested\n\n" + (
                "Hermes restarts once running turns finish." if forced else "The gateway is restarting."
            ) + " Chats reconnect on their next message; the Connections card shows when it's done.")
        return WebChatReply("## Gateway restarted\n\nChats reconnect on their next message.")
    refusal = platforms.parse_restart_refusal(error)
    if refusal is not None:
        # Shown as recorded (with when), which is what its "Restart anyway"
        # is checked against once pressed.
        return _refusal_reply(platforms.fresh_restart_refusal() or refusal, again=True)
    return WebChatReply(f"## Gateway restart failed\n\n{_fence(hermes_cli.output_tail(error, 500))}")


async def _restart(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    if args:
        return WebChatReply("## `/restart`\n\nUsage: `/restart` (no arguments). It asks before restarting.")
    age = platforms.gateway_restart_request_age()
    if age is not None:
        return WebChatReply(f"## Restart under way\n\nA gateway restart started {age} s ago and hasn't finished. "
                            "Nothing new was started.")
    # A refusal still fresh (this command's or the Connections card's) makes
    # the next question a "Restart anyway" for what Hermes named.
    refusal = platforms.fresh_restart_refusal()
    if not confirmed:
        if refusal is not None:
            return _refusal_reply(refusal, again=False)
        return WebChatReply(RESTART_CONFIRM, confirm="Restart the gateway", confirm_payload={"forced": False})
    if refusal is None:
        # "Restart the gateway", a confirmation that carries nothing, or a
        # "Restart anyway" whose refusal has gone: a plain restart, which
        # Hermes refuses while anything is live.
        return _restart_outcome(await asyncio.to_thread(platforms.restart_gateway, False))
    if payload != _forced_binding(refusal):
        # Only "Restart anyway" for this very refusal forces. An ordinary
        # question pressed after one was recorded (the Connections card's), or
        # a "Restart anyway" for an older one, never agreed to interrupt the
        # work it names: that is asked about now.
        return _refusal_reply(refusal, again=True)
    return _restart_outcome(await asyncio.to_thread(platforms.restart_anyway, str(payload["refusal"] or ""),
                                                    only_if_pending=False))


# ---- /rollback -----------------------------------------------------------------------------

_ROLLBACK_ALL = {"--all", "--force"}
_CHECKPOINT_REF_RE = re.compile(r"[1-9][0-9]{0,3}\Z|[0-9a-f]{7,40}\Z")
ROLLBACK_USAGE = "\n".join([
    "## `/rollback` — Hermes's file checkpoints",
    "",
    "Usage: `/rollback` lists this chat's checkpoints; `/rollback <number> [--all]` restores one.",
    "",
    "Hermes snapshots the files in this chat's folder before it changes them. A restore puts the files Hermes "
    "changed back (your own edits since are kept; `--all` overwrites them too) and removes the last exchange "
    "from the chat. It asks first.",
])


def _when(timestamp: str) -> str:
    try:
        return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(timestamp or "")


def _checkpoint_line(index: int, checkpoint: dict) -> str:
    short = str(checkpoint.get("hash") or "")[:7]
    message = " ".join(str(checkpoint.get("message") or "").split())
    return f"{index}. {_code(short)} · {_when(checkpoint.get('timestamp'))}" + (
        f" · {_escape(message[:120])}" if message else "")


async def _checkpoints(session: str) -> tuple[list[dict] | None, WebChatReply | None]:
    """(this chat's checkpoints, newest first, None) or (None, the reply that says why not)."""
    result = await hermes_runtime.run_helper("rollback", [session, "list"], timeout=120)
    if not result.get("ok"):
        return None, _failed("Checkpoints unavailable", result)
    listed = result.get("result") or {}
    if not listed.get("enabled"):
        return None, WebChatReply("## Checkpoints are off\n\nHermes doesn't take file checkpoints for this chat: "
                                  "they're turned off in its config.")
    rows = [row for row in listed.get("checkpoints") or [] if isinstance(row, dict)]
    return rows, None


def _pick(checkpoints: list[dict], ref: str) -> tuple[int, dict] | None:
    if ref.isdigit() and len(ref) < 7:
        index = int(ref)
        return (index, checkpoints[index - 1]) if 1 <= index <= len(checkpoints) else None
    found = [(i, row) for i, row in enumerate(checkpoints, 1) if str(row.get("hash") or "").startswith(ref)]
    return found[0] if len(found) == 1 else None


def _rollback_busy() -> WebChatReply:
    return WebChatReply("## Not now\n\nHermes is working in this chat. Restore a checkpoint once the turn ends.",
                        busy=True)


def _rollback_unreadable() -> WebChatReply:
    return WebChatReply("## Checkpoint not restored\n\nThis chat's messages couldn't be read, so there is no telling "
                        "which exchange a restore would remove. Nothing was restored. Try again in a moment.")


def _restored(checkpoint: str, restore_all: bool, answer: dict) -> WebChatReply:
    """What Hermes did restoring *checkpoint* (its full hash: its number in
    the list may have changed since the question)."""
    if not answer.get("success"):
        return WebChatReply(f"## Checkpoint not restored\n\nHermes couldn't restore it: "
                            f"{_escape(answer.get('error') or 'no reason given')}")
    restored_to = str(answer.get("restored_to") or "")[:7]
    reason = " ".join(str(answer.get("reason") or "").split())
    lines = [
        f"## Restored checkpoint {_code(checkpoint[:7])}",
        "",
        f"The files are back as they were at {_code(restored_to)}" + (f" ({_escape(reason)})" if reason else "")
        + (", your own edits included." if restore_all else "."),
    ]
    for key, label in (("skipped_user_edits", "Kept your own edits to"),
                       ("skipped_oversize", "Too big for any checkpoint, left as they are"),
                       ("failed_deletes", "Couldn't delete")):
        files = _names(answer.get(key))
        if files:
            lines.extend(["", f"{label}: {_code_list(files, 5)}."])
    if answer.get("history_removed"):
        lines.extend(["", "Hermes also removed the last exchange from this chat: reopen the chat to see it as "
                          "Hermes has it now."])
    return WebChatReply("\n".join(lines))


def _rollback_question(session: str, index: int, row: dict, restore_all: bool, newest: int | None,
                       moved_on: bool = False) -> WebChatReply:
    """Asks before restoring *row*. *newest*: the chat's last message as this
    asks (chat_reads.newest_message), so the last exchange it says goes."""
    what = ("overwrites every file in this chat's folder with its state then, **your own edits since "
            "included**" if restore_all else
            "puts back the files Hermes changed since (your own edits are kept)")
    lines = [f"## Restore checkpoint {index}?", ""]
    if moved_on:
        lines.extend(["This chat has changed since you were asked, so nothing was restored yet: its last exchange "
                      "is a different one now.", ""])
    lines.extend([
        _checkpoint_line(index, row),
        "",
        f"This {what}, and removes the last exchange from this chat.",
    ])
    return WebChatReply(
        "\n".join(lines),
        confirm=f"Restore checkpoint {index}" + (", overwriting my edits" if restore_all else ""),
        confirm_payload={"session": session, "hash": str(row.get("hash") or ""), "all": restore_all,
                         "newest": newest},
    )


async def _rollback(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    words = args.split()
    restore_all = any(word.lower() in _ROLLBACK_ALL for word in words)
    rest = [word for word in words if word.lower() not in _ROLLBACK_ALL]
    if len(rest) > 1 or (rest and not _CHECKPOINT_REF_RE.fullmatch(rest[0].lower())) or (restore_all and not rest):
        return WebChatReply(ROLLBACK_USAGE)
    session = _session(session_id)
    if not session:
        return _needs_chat("/rollback", "works on this chat's checkpoints")
    if not rest:
        checkpoints, refusal = await _checkpoints(session)
        if refusal is not None:
            return refusal
        if not checkpoints:
            return WebChatReply("## No checkpoints yet\n\nHermes hasn't changed any files in this chat's folder "
                                "since checkpoints were on.")
        lines = ["## Checkpoints for this chat", ""]
        lines.extend(_checkpoint_line(i, row) for i, row in enumerate(checkpoints, 1))
        lines.extend(["", "`/rollback <number>` restores one (it asks first); `--all` also overwrites your own "
                          "edits since."])
        return WebChatReply("\n".join(lines))
    ref = rest[0].lower()
    if chat.chat_busy(session):
        return _rollback_busy()
    # Read before the checkpoints: a turn that ends meanwhile makes the
    # button ask again.
    try:
        newest = await asyncio.to_thread(chat_reads.newest_message, session)
    except (StateDbUnavailable, sqlite3.Error):
        return _rollback_unreadable()
    checkpoints, refusal = await _checkpoints(session)
    if refusal is not None:
        return refusal
    # A confirmed restore is the checkpoint its question showed, by its full
    # hash, in the session and mode it was shown for: a turn since may have
    # taken a new checkpoint, so the number may name another one by now. A
    # confirmation that carries no such checkpoint (or another session's) asks again.
    bound = confirmed and payload.get("session") == session and payload.get("all") == restore_all
    asked = str(payload.get("hash") or "") if bound else ""
    if not asked:
        picked = _pick(checkpoints or [], ref)
        if picked is None:
            count = len(checkpoints or [])
            return WebChatReply(f"## No checkpoint {_escape(ref)}\n\nThis chat has {count} "
                                f"{plural(count, 'checkpoint')}: `/rollback` lists them.")
        return _rollback_question(session, *picked, restore_all, newest)
    listed = next(((i, row) for i, row in enumerate(checkpoints or [], 1) if str(row.get("hash") or "") == asked),
                  None)
    if listed is None:
        return WebChatReply(f"## Checkpoint not restored\n\nThe checkpoint you confirmed ({_code(asked[:7])}) isn't "
                            "in this chat's list any more, so nothing was restored. `/rollback` lists the ones "
                            "there are now.")
    # Hermes removes the chat's last exchange, whichever that is: after a turn
    # since the question it would be one the user was never asked about.
    try:
        newest = await asyncio.to_thread(chat_reads.newest_message, session)
    except (StateDbUnavailable, sqlite3.Error):
        return _rollback_unreadable()
    if "newest" not in payload or payload["newest"] != newest:
        return _rollback_question(session, *listed, restore_all, newest, moved_on=True)
    result = await hermes_runtime.run_helper(
        "rollback", [session, "restore", asked, *(["--all"] if restore_all else [])], timeout=360,
    )
    if not result.get("ok"):
        if result.get("reason") == "session_busy":
            return _rollback_busy()
        return _failed("Checkpoint not restored", result)
    return _restored(asked, restore_all, result.get("result") or {})


# ---- /update -------------------------------------------------------------------------------

# How long a started `hermes update --yes` gets to fail at once.
UPDATE_FAIL_FAST_S = 10
PLAN_LINES_SHOWN = 40
UPDATE_RUNNING = ("## Not updating again\n\nAn update is already running. The Version card shows the new version when it's "
                  "done.")
# Whether a `hermes update` started here still runs. Taken on the event loop,
# so of two confirmations only one starts; given back by the thread that sees
# the update end. A dashboard restart forgets it.
_update_running = False


def _update_plan() -> str:
    """`hermes update --plan` (read-only), or why it couldn't be read."""
    try:
        return _plain(hermes_cli.run_hermes("update", "--plan", timeout=90))
    except RuntimeError as exc:
        return f"(the update plan couldn't be read: {exc})"


def _start_update() -> str | None:
    """Start the update _update took _update_running for, in a worker thread.
    One left running (None) holds it until _update_ended."""
    global _update_running
    output = ""
    try:
        output = hermes_cli.start_hermes("update", "--yes", wait_s=UPDATE_FAIL_FAST_S, on_exit=_update_ended)
        return output
    finally:
        if output is not None:
            _update_running = False


def _update_ended(error: str | None) -> None:
    """The update _start_update left running has ended (the reaper's thread)."""
    global _update_running
    _update_running = False
    version.get_version_info.cache_clear()
    if error is None:
        logger.info("hermes update finished")


def _plan_block(plan: str) -> str:
    lines = plan.splitlines()
    shown = "\n".join(lines[:PLAN_LINES_SHOWN]) + (
        f"\n… {len(lines) - PLAN_LINES_SHOWN} more lines" if len(lines) > PLAN_LINES_SHOWN else "")
    return _fence(shown or "(no plan printed)")


def _turns_in_flight_reply(turns: list[dict]) -> WebChatReply:
    count = len(turns)
    return WebChatReply("\n".join([
        "## Not updating yet",
        "",
        f"{count} chat {plural(count, 'turn')} {'is' if count == 1 else 'are'} running or queued here. "
        "Updating restarts Hermes's gateway, which would drop them: send `/update` again once they're done.",
    ]))


async def _update(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    if args:
        return WebChatReply("## `/update`\n\nUsage: `/update` (no arguments). It checks first and asks before "
                            "updating.")
    global _update_running
    if _update_running:
        return WebChatReply(UPDATE_RUNNING)
    if confirmed:
        turns = chat.chat_turns_in_flight()
        if turns:
            return _turns_in_flight_reply(turns)
        _update_running = True
        try:
            # Shielded: a request dropped here must not keep the thread that
            # gives _update_running back from running.
            output = await asyncio.shield(asyncio.to_thread(_start_update))
        except RuntimeError as exc:
            return WebChatReply(f"## Update failed\n\n{_fence(hermes_cli.output_tail(str(exc), 800))}")
        if output is not None:
            version.get_version_info.cache_clear()
            return WebChatReply(f"## `hermes update` finished\n\n{_fence(hermes_cli.output_tail(_plain(output), 800))}")
        return WebChatReply("\n".join([
            "## Updating Hermes",
            "",
            "`hermes update --yes` is running. When the new code is in, Hermes restarts its gateway once running "
            "work finishes: every chat's connection drops then and reconnects on its next message. The Version "
            "card shows the new version when it's done.",
        ]))
    info, plan = await asyncio.gather(asyncio.to_thread(version.check_for_updates), asyncio.to_thread(_update_plan))
    installed = str(info.get("version") or "unknown")
    state, detail = info.get("check_result"), str(info.get("check_detail") or "")
    if info.get("check_error"):
        return WebChatReply(f"## Update check failed\n\n{_escape(info['check_error'])}")
    if state != "available":
        verdict = {
            "current": f"Hermes is up to date ({_code('v' + installed)}).",
            "checking": "Another update check is running: try again in a moment.",
        }.get(state, f"Hermes's update check said something the dashboard doesn't recognise: {_escape(detail)}")
        return WebChatReply(f"## No update to install\n\n{verdict}")
    target = f" {_code('v' + detail)}" if detail else ""
    return WebChatReply("\n".join([
        f"## Update Hermes to{target or ' the new version'}?",
        "",
        f"Installed: {_code('v' + installed)}. Hermes's plan (`hermes update --plan`):",
        "",
        _plan_block(plan),
        "",
        "The update restarts Hermes's gateway once running work finishes, which drops every chat's connection "
        "(they reconnect on their next message). The dashboard won't start it while any chat turn here is "
        "running or queued.",
    ]), confirm="Update Hermes")


# ---- /export -------------------------------------------------------------------------------

EXPORT_KEEP_S = 15 * 60
# Shorter than EXPORT_KEEP_S: a folder an export is still writing is never
# old enough for the sweep (_sweep_export_folders).
EXPORT_TIMEOUT_S = 600
# Kept for download at once: at most this many archives, of at most this
# many bytes in all. The oldest go first; the newest stays whatever its size
# (the disk reserve bounds that one).
EXPORT_KEEP_COUNT = 3
EXPORT_KEEP_BYTES = 2 * 1024 ** 3
# A folder per archive, in the dashboard's own data folder: what a restart
# leaves there (it forgets every link) goes as the dashboard starts
# (sweep_exports_left_behind).
EXPORT_DIR = config.DASHBOARD_DATA_DIR / "exports"
EXPORT_FOLDER_PREFIX = "hermes-os-export-"
# Hermes's temp folder while it exports, in the export's own folder: Hermes
# copies the profile into its temp folder (tempfile, which TMPDIR moves) and
# packs the archive from that copy. There the room held for the export counts
# the copy, and what removes the folder (a failed export, the sweep as the
# dashboard starts) takes the copy too. The system's is RAM on some hosts.
EXPORT_TEMP = "tmp"
# Where versions before EXPORT_DIR made those folders (tempfile.mkdtemp).
OLD_EXPORT_PARENT = Path(tempfile.gettempdir())
# How often the archives whose links have expired go while nobody asks for a
# download or an export (each of which removes them too).
EXPORT_PRUNE_EVERY_S = 60
# How often a running export's folder is measured against the room held for
# it (_export_profile stops Hermes once it holds more). Between two looks
# Hermes can write past the room by what it writes in that time (and one
# walk), and a copy that runs away writes fast: at one look a second, one on
# an SSD was 1.2 GB past its room when it was stopped, more than the reserve
# the room is there to keep (disk_space.MIN_FREE_BYTES). At four looks a
# second it gets a quarter of that time. Each look walks the folder, Hermes's
# copy of the profile file by file (milliseconds for a few thousand files),
# so not more often; the folder's removal as it is stopped gives back what
# was written.
EXPORT_WATCH_EVERY_S = 0.25
EXPORT_RUNNING = "An export is already running. Try again once it has finished."
_PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_EXPORT_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
EXPORT_USAGE = "\n".join([
    "## `/export` — a Hermes profile archive",
    "",
    "In Hermes, `/export` packs a whole profile (its config, memories, skills and sessions; credential files "
    "left out, secrets scrubbed) into a `.tar.gz`, not this conversation.",
    "",
    "- `/export profile` — this Hermes's profile, as a download (it asks first)",
    "- `/export <name>` — another profile by name",
    "",
    "To download this conversation instead, use `/save md` (or `json`, `html`).",
])


@dataclass
class _Export:
    path: Path
    name: str
    made: float
    size: int


class _ExportRefused(Exception):
    """An export the dashboard won't start, let go on, or keep: (a title, why in a plain sentence)."""


_exports: dict[str, _Export] = {}
# The folder of the export running now, if any: one runs at a time, and a
# request meanwhile is refused, not queued. Changed under disk_space.space_lock.
_running: set[Path] = set()
# The timer that removes expired archives (start_pruning_exports), while the dashboard runs.
_pruning: asyncio.Task | None = None


def _active_profile() -> str:
    """The profile `hermes` runs as on this machine: the sticky one
    (~/.hermes/active_profile, Hermes's get_active_profile), else "default"."""
    try:
        name = (config.HERMES_HOME / "active_profile").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return "default"
    return name if _PROFILE_RE.fullmatch(name) else "default"


def _profile_name(word: str) -> str | None:
    """The profile `/export <word>` names, if it exists."""
    if word.lower() == "profile":
        return _active_profile()
    name = word.lower()
    if not _PROFILE_RE.fullmatch(name):
        return None
    if name == "default" or (config.HERMES_HOME / "profiles" / name).is_dir():
        return name
    return None


def _forget_export(token: str) -> None:
    entry = _exports.pop(token, None)
    if entry is not None:
        shutil.rmtree(entry.path.parent, ignore_errors=True)


def _prune_exports(now: float) -> None:
    for token, entry in list(_exports.items()):
        if now - entry.made > EXPORT_KEEP_S or not entry.path.is_file():
            _forget_export(token)
    _sweep_export_folders(now)


def _last_written(folder: Path, owner: int) -> float | None:
    """When *folder*, or anything in it, last changed. None for anything but
    a real folder (never a link) of *owner*'s, or one that is gone."""
    try:
        if folder.is_symlink() or not folder.is_dir():
            return None
        info = folder.lstat()
        if info.st_uid != owner:
            return None
        return max([info.st_mtime, *(item.lstat().st_mtime for item in folder.iterdir())])
    except OSError:
        return None


def _sweep_export_folders(now: float, starting: bool = False) -> None:
    """Remove the export folders no link names once nothing in them has
    changed for EXPORT_KEEP_S: those a dashboard run before this one left in
    EXPORT_DIR (a restart forgets every link), and in OLD_EXPORT_PARENT,
    where versions before EXPORT_DIR made them. As the dashboard starts
    (*starting*), those in EXPORT_DIR go whatever their age: the run that
    made them, and its links, are gone. Only real folders named
    EXPORT_FOLDER_PREFIX… of the dashboard's user (whom EXPORT_DIR belongs
    to: the dashboard made it); a link is never followed."""
    try:
        EXPORT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner = EXPORT_DIR.stat().st_uid
    except OSError:
        return
    kept = {entry.path.parent for entry in _exports.values()}
    for parent in (EXPORT_DIR, OLD_EXPORT_PARENT):
        # Another dashboard (staging, an older version) may be making one in
        # the system temp folder now: those go only once old.
        any_age = starting and parent == EXPORT_DIR
        try:
            folders = [path for path in parent.iterdir() if path.name.startswith(EXPORT_FOLDER_PREFIX)]
        except OSError:
            continue
        for folder in folders:
            if folder in kept or folder in _running:
                continue
            written = _last_written(folder, owner)
            if written is not None and (any_age or now - written > EXPORT_KEEP_S):
                shutil.rmtree(folder, ignore_errors=True)


def sweep_exports_left_behind() -> None:
    """As the dashboard starts: remove the archives a run before this one
    left (app.main). Never raises: a dashboard that can't sweep them still
    starts, and the next export or download removes them once old."""
    try:
        _sweep_export_folders(time.time(), starting=True)
    except Exception:
        logger.warning("Couldn't remove the profile exports a restart left behind", exc_info=True)


async def _prune_exports_on_a_timer() -> None:
    """_prune_exports every EXPORT_PRUNE_EVERY_S. On the event loop, as the
    export and download requests run it: never at the same time as theirs,
    and it keeps what theirs keeps (an archive whose link still works, the
    export running now)."""
    while True:
        await asyncio.sleep(EXPORT_PRUNE_EVERY_S)
        try:
            _prune_exports(time.time())
        except Exception:
            logger.warning("Couldn't remove the profile exports whose links have expired", exc_info=True)


async def start_pruning_exports() -> None:
    """As the dashboard starts (app.main): an archive whose link has expired
    goes on a timer, not only on the next export or download, which may
    never come."""
    global _pruning
    _pruning = asyncio.get_running_loop().create_task(_prune_exports_on_a_timer(), name="export-prune")


async def stop_pruning_exports() -> None:
    """As the dashboard stops (app.main): the timer ends, and is waited for."""
    global _pruning
    task, _pruning = _pruning, None
    if task is not None:
        task.cancel()
        await asyncio.wait({task})


def _keep_export(entry: _Export) -> str:
    """Keep *entry*'s archive for download; returns its link's token. The
    oldest kept go first while there are more than EXPORT_KEEP_COUNT, or
    more than EXPORT_KEEP_BYTES in all; never the new one."""
    token = secrets.token_urlsafe(24)
    _exports[token] = entry
    while len(_exports) > 1 and (len(_exports) > EXPORT_KEEP_COUNT
                                 or sum(kept.size for kept in _exports.values()) > EXPORT_KEEP_BYTES):
        _forget_export(next(iter(_exports)))
    return token


def _profile_bytes(name: str) -> int:
    """What *name*'s folder holds (the default profile's is HERMES_HOME, the
    other profiles' folders in it left out), through no link inside it: more
    than its archive takes, which Hermes compresses and leaves credentials
    out of. What goes, or can't be read, meanwhile counts for nothing."""
    root = config.HERMES_HOME if name == "default" else config.HERMES_HOME / "profiles" / name
    skip = config.HERMES_HOME / "profiles"
    total, pending = 0, [root]
    while pending:
        path = pending.pop()
        try:
            total += path.lstat().st_size
            if path.is_dir() and (path == root or not path.is_symlink()):
                pending.extend(item for item in path.iterdir() if item != skip)
        except OSError:
            continue
    return total


def _export_profile(name: str) -> tuple[Path, str]:
    """`hermes profile export <name> -o <file>` into a folder of its own in
    EXPORT_DIR, with Hermes's temp folder in it too (EXPORT_TEMP): (the
    archive, its file name). _ExportRefused while another export runs, or
    when the disk would be left with less than the reserve uploads and mirror
    pulls keep (disk_space): before it starts, by twice what the profile
    holds (Hermes's copy of it, then the archive) and the room unfinished
    uploads were promised, and after, by what the archive took (it is
    removed). Meanwhile the room it was let in by is held for it
    (disk_space.hold): no other writer takes it, and it takes no more:
    Hermes is stopped once its folder holds more than that (looked at every
    EXPORT_WATCH_EVERY_S), _ExportRefused. Only the archive is kept: what
    Hermes leaves in its temp folder goes when it ends, however it ends."""
    size = _profile_bytes(name)
    # Hermes's copy of the profile and the archive it packs from it are on
    # the disk together until Hermes removes the copy; the archive, which is
    # compressed and leaves credentials out, takes no more than the profile.
    # The hold shrinks by what both have written (disk_space._held_bytes).
    room = 2 * size
    reserve = chat_files.human_size(disk_space.MIN_FREE_BYTES)
    EXPORT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Let in, given its folder and its room held in one step, under the lock
    # uploads and mirror pulls are measured under: the next request sees it
    # running, and the next writer the room as taken.
    with disk_space.space_lock:
        if _running:
            raise _ExportRefused("Export not started", EXPORT_RUNNING)
        if not disk_space.room_for(EXPORT_DIR, room, chat_files.promised_bytes(EXPORT_DIR)):
            raise _ExportRefused("Export not started", (
                f"The disk doesn't have room for it: the {_code(name)} profile holds "
                f"{chat_files.human_size(size)}, and Hermes copies it before packing it, so an export needs "
                f"twice that, while {reserve} has to stay free for Hermes's history and the dashboard's own "
                "store. Free some space, then try again."))
        folder = Path(tempfile.mkdtemp(prefix=EXPORT_FOLDER_PREFIX, dir=EXPORT_DIR))
        _running.add(folder)
        disk_space.hold(folder, room)
    filename = f"hermes-profile-{name}-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    archive = folder / filename
    temp = folder / EXPORT_TEMP

    def over_its_room() -> str | None:
        # The room held is an estimate made before Hermes started: a profile
        # that grows meanwhile, or a Hermes that copies more than the profile
        # (the Hermes home holds the dashboard's data folder, this export's
        # folder in it), would write on into the room the others were refused.
        written = disk_space.over_hold(folder)
        return None if written is None else f"its folder held {written} bytes, more than the {room} held for it"

    try:
        temp.mkdir(mode=0o700)
        # TMPDIR is what Python's tempfile reads first; TEMP and TMP after it.
        try:
            hermes_cli.run_hermes("profile", "export", name, "-o", str(archive), timeout=EXPORT_TIMEOUT_S,
                                  extra_env=dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp)),
                                  stop=over_its_room, poll_s=EXPORT_WATCH_EVERY_S)
        except hermes_cli.HermesStopped as exc:
            logger.warning("Stopped the export of the %s profile: %s", name, exc.reason)
            raise _ExportRefused("Export stopped", (
                f"Hermes was taking more room than was set aside for the export ({chat_files.human_size(room)}, "
                f"twice what the {_code(name)} profile holds), so it was stopped: {reserve} has to stay free for "
                "Hermes's history and the dashboard's own store. Nothing of the export was kept. Try again; if "
                f"it's stopped again, export the profile in a terminal with {_code(f'hermes profile export {name}')}."
            )) from exc
        # What Hermes left there goes before the disk is measured again; one
        # that can't be removed fails the export (the folder goes below).
        shutil.rmtree(temp)
        if not archive.is_file():
            raise RuntimeError("hermes profile export left no archive")
        archive.chmod(0o600)
        with disk_space.space_lock:
            # Measured as the disk is now, archive and all: the room held
            # for it isn't counted against it.
            disk_space.release(folder)
            if not disk_space.room_for(EXPORT_DIR, 0, chat_files.promised_bytes(EXPORT_DIR)):
                raise _ExportRefused("Export removed", (
                    f"The archive left less than {reserve} free on the disk, which Hermes's history and the "
                    "dashboard's own store need, so it was deleted. Free some space, then try again."))
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        with disk_space.space_lock:
            disk_space.release(folder)
            _running.discard(folder)
    return archive, filename


def export_file(token: str) -> tuple[Path, str] | None:
    """(the archive, its download name) a /chat/hermes-export link names, while it is kept."""
    if not _EXPORT_TOKEN_RE.fullmatch(token or ""):
        return None
    _prune_exports(time.time())
    entry = _exports.get(token)
    return (entry.path, entry.name) if entry is not None else None


async def _export(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    words = args.split()
    if not words:
        return WebChatReply(EXPORT_USAGE)
    if len(words) > 1 or words[0].startswith("-"):
        return WebChatReply("## `/export`\n\nHere `/export` takes one word, `profile` or a profile's name: the "
                            f"archive downloads in your browser, so there's no `-o`.\n\n{EXPORT_USAGE}")
    # A confirmed export is of the profile its question named: "profile" may
    # name another one by now. A confirmation that carries none asks again.
    asked = str(payload.get("profile") or "") if confirmed else ""
    name = _profile_name(asked or words[0])
    if name is None:
        return WebChatReply(f"## No profile {_code(asked or words[0])}\n\nHermes has no profile by that name. "
                            "`/export profile` exports this Hermes's own.")
    if name != asked:
        return WebChatReply("\n".join([
            f"## Export the {_code(name)} profile?",
            "",
            "Hermes packs it into a `.tar.gz`: its config, memories, skills and sessions, with credential files "
            "left out and secrets it recognises scrubbed. Read it through before you share it. The download "
            f"stays available for {EXPORT_KEEP_S // 60} minutes. A big profile takes a while.",
        ]), confirm=f"Export the {name} profile", confirm_payload={"profile": name})
    _prune_exports(time.time())
    try:
        archive, filename = await asyncio.to_thread(_export_profile, name)
    except _ExportRefused as exc:
        title, why = exc.args
        return WebChatReply(f"## {title}\n\n{why}")
    except (RuntimeError, OSError) as exc:
        return WebChatReply(f"## Export failed\n\n{_fence(hermes_cli.output_tail(str(exc), 600))}")
    now = time.time()
    _prune_exports(now)
    size = archive.stat().st_size
    token = _keep_export(_Export(path=archive, name=filename, made=now, size=size))
    return WebChatReply(
        f"## Exported the {_code(name)} profile\n\n{size / 1_048_576:.1f} MB. Your browser downloads "
        f"{_code(filename)}; the button downloads it again for {EXPORT_KEEP_S // 60} minutes.",
        view={"download": {"href": f"/chat/hermes-export/{token}", "name": filename}},
    )


# ---- /plugins ------------------------------------------------------------------------------


def _plugin_rows(text: str) -> list[dict] | None:
    try:
        rows = json.loads(text)
    except ValueError:
        start = text.find("[")
        try:
            rows = json.loads(text[start:]) if start >= 0 else None
        except ValueError:
            return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return rows


def _cell(value: object, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    return _escape(text[:limit] + ("…" if len(text) > limit else "")) or "—"


def _list_plugins() -> tuple[list[dict] | None, str]:
    """(`hermes plugins list --json` rows, "") or (None, the plain listing)
    for a Hermes without --json."""
    try:
        rows = _plugin_rows(hermes_cli.run_hermes("plugins", "list", "--json", timeout=60))
        if rows is not None:
            return rows, ""
    except RuntimeError as exc:
        logger.info("hermes plugins list --json: %s", exc)
    for args in (("plugins", "list", "--plain"), ("plugins", "list")):
        try:
            return None, _plain(hermes_cli.run_hermes(*args, timeout=60))
        except RuntimeError as exc:
            error = exc
    raise error


async def _plugins(args: str, session_id: str, confirmed: bool, payload: dict) -> WebChatReply:
    if args:
        return WebChatReply("## `/plugins`\n\nHere `/plugins` lists Hermes's plugins. To update them or switch "
                            "auto-update, run `hermes plugins …` in a terminal.")
    try:
        rows, plain = await asyncio.to_thread(_list_plugins)
    except RuntimeError as exc:
        return WebChatReply(f"## Plugins unavailable\n\n{_fence(hermes_cli.output_tail(str(exc), 500))}")
    if rows is None:
        return WebChatReply(f"## Hermes plugins\n\n{_fence(plain or '(no plugins)')}")
    if not rows:
        return WebChatReply("## Hermes plugins\n\nNo plugins installed.")
    enabled = sum(1 for row in rows if str(row.get("status") or "").lower() == "enabled")
    lines = [
        "## Hermes plugins",
        "",
        f"{len(rows)} {plural(len(rows), 'plugin')}, {enabled} enabled.",
        "",
        "| Plugin | Status | Version | Source | Description |",
        "|---|---|---|---|---|",
    ]
    for row in sorted(rows, key=lambda r: (str(r.get("status") or "") != "enabled", str(r.get("name") or ""))):
        removed = row.get("removed")
        status = _cell(row.get("status"), 20) + (
            f" ({_cell(removed, 60)})" if isinstance(removed, str) and removed.strip()
            else " (removed from the catalog)" if removed is True else "")
        lines.append(f"| {_cell(row.get('name'), 60)} | {status} | {_cell(row.get('version'), 20)} | "
                     f"{_cell(row.get('source'), 40)} | {_cell(row.get('description'))} |")
    return WebChatReply("\n".join(lines))


# ---- dispatch ------------------------------------------------------------------------------

_HANDLERS = {
    "/btw": _btw,
    "/reload-skills": _reload_skills,
    "/reload-mcp": _reload_mcp,
    "/disk-cleanup": _disk_cleanup,
    "/restart": _restart,
    "/rollback": _rollback,
    "/update": _update,
    "/export": _export,
    "/plugins": _plugins,
}
assert set(_HANDLERS) == HERMES_SIDE_COMMANDS


async def run_hermes_side_command(command: str, args: str, *, session_id: str, confirmed: bool,
                                  payload: dict | None = None) -> WebChatReply:
    """Do *command* (a HERMES_SIDE_COMMANDS name, canonical) for the chat on
    *session_id* ("" for a new chat that has none yet). *confirmed*: the user
    pressed the button a reply with `confirm` showed. *payload*: that reply's
    confirm_payload ({} for none); each handler gets it as its fourth argument."""
    handler = _HANDLERS.get(command)
    if handler is None:
        raise ValueError(f"not a Hermes side command: {command}")
    payload = dict(payload or {}) if confirmed else {}
    return await handler((args or "").strip(), session_id or "", confirmed, payload)
