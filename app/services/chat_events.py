"""Normalize ACP session updates for the dashboard chat stream.

The browser receives intentionally small, presentation-safe payloads. ACP's
``raw_input`` / ``raw_output`` fields are never forwarded because they may
contain large file bodies or credential-like values. Human-readable ACP titles
and polished content are used instead and details remain collapsed in the UI.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from app.services.chat_redaction import redact_sensitive_data, redact_sensitive_text

MAX_TOOL_DETAIL_CHARS = 1800
MAX_TOOL_TITLE_CHARS = 240
MAX_TOOL_KIND_CHARS = 80
MAX_LOCATION_PATH_CHARS = 500


def _truncate(value: str, limit: int = MAX_TOOL_DETAIL_CHARS) -> str:
    value = redact_sensitive_text(value).strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 35)].rstrip() + "\n… detail truncated by dashboard"


def _safe_text(value: Any, limit: int) -> str:
    return _truncate(str(value or ""), limit)


def _tool_text(content: Any) -> str:
    lines: list[str] = []
    for item in content or []:
        item_type = getattr(item, "type", "")
        if item_type == "content":
            block = getattr(item, "content", None)
            text = getattr(block, "text", None)
            if text:
                lines.append(str(text))
        elif item_type == "diff":
            path = getattr(item, "path", "file")
            lines.append(f"File change: {path}")
        elif item_type == "terminal":
            terminal_id = getattr(item, "terminal_id", "")
            lines.append(f"Terminal session: {terminal_id}" if terminal_id else "Terminal session")
    return "\n\n".join(lines)


def _tool_detail(content: Any) -> str:
    return _truncate(_tool_text(content))


# A command's result (its output, error or exit code) reads the same on a live
# turn's timeline and a saved one's (tool_result_detail): output first, cut
# where it is long, then the other fields as "name: value" lines.
# Hermes cuts each field of a result it polishes for a live turn to its first
# 400 characters once it is over 500 (acp_adapter/tools.py: _truncate_text(
# value, limit=500)); a saved output is cut the same way, so both show one head.
MAX_RESULT_OUTPUT_CHARS = 500
MAX_RESULT_FIELD_CHARS = 300
# How much of an execute_code result Hermes sends a live turn (_truncate_text's
# default limit).
MAX_EXECUTE_CODE_RESULT_CHARS = 5000


def _present(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _result_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    # str() first: redact_sensitive_text reads a falsy value such as exit code 0 as "".
    return redact_sensitive_text(str(value)).strip()


def _hermes_cut(text: str, limit: int) -> str:
    """*text* as Hermes cuts it for a live turn (acp_adapter/tools.py
    _truncate_text): its first limit - 100 characters and a marker."""
    if len(text) <= limit:
        return text
    return f"{text[:max(0, limit - 100)]}\n... ({len(text)} chars total, truncated)"


def _result_output(value: Any) -> str:
    # Cut before it is redacted and stripped, as Hermes cut it: the same head,
    # and the same total in the marker.
    return _result_text(_hermes_cut(str(value), MAX_RESULT_OUTPUT_CHARS)) if _present(value) else ""


def _result_field(name: str, value: Any) -> str:
    # Scrubbed by its name too: a result's "token" field is a secret whatever its value looks like.
    text = _result_text(redact_sensitive_data(value, key=name))
    if len(text) > MAX_RESULT_FIELD_CHARS:
        text = text[: MAX_RESULT_FIELD_CHARS - 1].rstrip() + "…"
    return f"{name}: {text}"


def tool_result_detail(result: Mapping[str, Any]) -> str | None:
    """How a timeline row shows a command's result, or None if *result* has
    no output, error or exit code (it is some other tool's).

    *result* is the result's fields: the JSON a saved turn stores, or the
    fields Hermes polished that JSON into for the live turn. The row shows
    the output, then the error, exit code and other fields, and last how
    much of a long output Hermes kept and where it saved the rest.
    """
    if not any(_present(result.get(name)) for name in ("output", "error", "exit_code")):
        return None
    note = result.get("truncation_note")
    laid_out = {"output", "error", "exit_code", "truncation_note"}
    if _present(note):
        # The note names the full output's size and where it was saved.
        laid_out |= {"output_total_chars", "full_output_path"}
    trailer = [
        _result_field(label, result.get(name))
        for name, label in (("error", "error"), ("exit_code", "exit code"))
        if _present(result.get(name))
    ]
    trailer += [
        _result_field(name, value)
        for name, value in result.items()
        if name not in laid_out and _present(value)
    ]
    if _present(note):
        trailer.append(_result_text(note))
    output = _result_output(result.get("output"))
    return "\n\n".join(part for part in (output, "\n".join(trailer)) if part)


# Hermes polishes a tool result as Markdown: "terminal result", then one
# "- **output:** hello" bullet per field of the result's JSON, in its order.
# The timeline shows plain text, so that markup goes; the values stay as Hermes
# sent them.
_RESULT_HEADER = re.compile(r"[\w.-]+ result")
_RESULT_FIELD = re.compile(r"^[ \t]*[-*+][ \t]+\*\*([^*\n]+?):\*\*[ \t]?", re.MULTILINE)
# A field's name is a key of the result's JSON, such as exit_code.
_RESULT_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*")


def _fields_after_output(text: str, candidates: list[re.Match], named: set[str]) -> list[re.Match]:
    """The fields Hermes wrote after a command's output, from the field-like
    lines that follow the output's bullet in *text*.

    The output is printed as it is, so it can hold lines such as a Markdown
    file's "- **Note:** beta". The fields after it are the run of bullets that
    ends the result: one line each but the last (an error may run on), each
    a JSON key not *named* yet. Field-like lines above that run are output.
    """
    after: list[re.Match] = []
    for field in reversed(candidates):
        name = field.group(1)
        if name in named or not _RESULT_FIELD_NAME.fullmatch(name):
            break
        if after and text.count("\n", field.end(), after[0].start()) != 1:
            break
        named = named | {name}
        after.insert(0, field)
    return after


def _polished_result(text: str) -> tuple[str, dict[str, str]] | None:
    """A polished result's header line and fields, None if *text* is not one."""
    fields = list(_RESULT_FIELD.finditer(text))
    header = text[: fields[0].start()].strip() if fields else ""
    if not _RESULT_HEADER.fullmatch(header):
        return None
    output = next((i for i, field in enumerate(fields) if field.group(1) == "output"), None)
    if output is not None:
        before = fields[: output + 1]
        fields = before + _fields_after_output(text, fields[output + 1:], {field.group(1) for field in before})
    ends = [field.start() for field in fields[1:]] + [len(text)]
    return header, {field.group(1): text[field.end():end].rstrip() for field, end in zip(fields, ends)}


def _execute_code_text(result: Mapping[str, Any]) -> str:
    """The text Hermes sends a live turn for an execute_code result, built
    from the result's JSON as acp_adapter/tools.py _format_execute_code_result
    builds it: the exit code, then Warning:, Output: and Error: sections."""
    exit_code = result.get("exit_code")
    parts = [f"Exit code: {exit_code}" if exit_code is not None else "Execution complete"]
    if result.get("stdout_truncated"):
        total, captured, omitted = (
            result.get(key) for key in ("stdout_bytes_total", "stdout_bytes_captured", "stdout_bytes_omitted")
        )
        if all(isinstance(value, int) for value in (captured, total, omitted)):
            parts.extend(["", f"Output truncated: captured {captured:,} of {total:,} bytes ({omitted:,} omitted)."])
        else:
            parts.extend(["", "Output truncated."])
    for label, value in (
        ("Warning:", str(result.get("warning") or "").strip()),
        ("Output:", str(result.get("output") or "")),
        ("Error:", str(result.get("error") or "")),
    ):
        if value:
            parts.extend(["", label, value])
    return _hermes_cut("\n".join(parts), MAX_EXECUTE_CODE_RESULT_CHARS)


def execute_code_result_detail(result: Mapping[str, Any]) -> str:
    """How a saved turn's timeline row shows an execute_code result: as the
    live row shows the text Hermes made of it."""
    return _text_detail(_execute_code_text(result))


def _timeline_detail(content: Any) -> str:
    return _text_detail(_tool_text(content))


def _text_detail(text: str) -> str:
    """How a timeline row shows the text Hermes sent for a tool's result."""
    polished = _polished_result(text)
    if polished is not None:
        header, fields = polished
        detail = tool_result_detail(fields)
        if detail is not None:
            return _truncate(detail)
        # Another tool's result: its fields as Hermes sent them, without the header.
        text = text.strip().removeprefix(header)
    return _truncate(_RESULT_FIELD.sub(r"\1: ", text))


def _locations(update: Any) -> list[dict]:
    locations = []
    for location in getattr(update, "locations", None) or []:
        path = getattr(location, "path", None)
        if not path:
            continue
        locations.append({
            "path": _safe_text(path, MAX_LOCATION_PATH_CHARS),
            "line": getattr(location, "line", None),
        })
    return locations


def serialize_permission_request(
    request_id: str,
    tool_call: Any,
    options: Any,
) -> dict:
    """Build a bounded, presentation-safe permission request event."""
    safe_options = []
    for option in options or []:
        kind = str(getattr(option, "kind", "") or "")
        option_id = str(getattr(option, "option_id", "") or "")
        if kind in {"reject_always", "deny_always"} or option_id in {
            "reject_always",
            "deny_always",
        }:
            continue
        safe_options.append({
            "id": option_id,
            "kind": _safe_text(kind, MAX_TOOL_KIND_CHARS),
            "name": _safe_text(getattr(option, "name", ""), MAX_TOOL_TITLE_CHARS),
        })

    return {
        "event": "permission_request",
        "data": {
            "id": request_id,
            "tool_call_id": str(getattr(tool_call, "tool_call_id", "") or ""),
            "title": _safe_text(
                getattr(tool_call, "title", "") or "Hermes tool",
                MAX_TOOL_TITLE_CHARS,
            ),
            "kind": _safe_text(
                getattr(tool_call, "kind", "") or "other",
                MAX_TOOL_KIND_CHARS,
            ),
            "detail": _tool_detail(getattr(tool_call, "content", None)),
            "locations": _locations(tool_call),
            "options": safe_options,
        },
    }


def serialize_question_request(request_id: str, question: str, choices: list[str],
                               free_text: bool, multi: bool, tool_call_id: str = "") -> dict:
    """A question Hermes's clarify tool asks (acp_adapter/elicitation.py), as
    a permission_request event the chat renders as a question card: its
    *choices* (each an option "choice-N"), a typed answer when *free_text*
    (option "answer"), several choices at once when *multi*, and Skip."""
    safe_choices = [_safe_text(choice, MAX_TOOL_TITLE_CHARS) for choice in choices[:MAX_QUESTION_CHOICES]]
    options = [] if multi else [
        {"id": f"choice-{index}", "kind": "allow_once", "name": choice}
        for index, choice in enumerate(safe_choices)
    ]
    options.append({"id": "skip", "kind": "reject_once", "name": "Skip"})
    return {
        "event": "permission_request",
        "data": {
            "id": request_id,
            "tool_call_id": tool_call_id,
            "title": _safe_text(question or "Hermes has a question", MAX_TOOL_TITLE_CHARS),
            "kind": "question",
            "detail": "",
            "locations": [],
            "options": options,
            "question": {
                "text": _safe_text(question, MAX_TOOL_DETAIL_CHARS),
                "choices": safe_choices,
                "free_text": free_text,
                "multi": multi,
            },
        },
    }


# How much of a plan (Hermes's todo list, ACP "plan") a turn shows.
MAX_PLAN_ENTRIES = 50
MAX_PLAN_ENTRY_CHARS = 300
MAX_QUESTION_CHOICES = 20
# Updates about the session rather than the turn's progress (see
# serialize_acp_update): chat.py keeps the latest of each for the session.
SESSION_STATE_EVENTS = frozenset({"usage", "edit_mode"})
# The edit approval policy behind each ACP mode (acp_adapter/modes.py): a
# config_option_update names the policy, a current_mode_update the mode.
EDIT_POLICY_MODES = {"ask": "default", "workspace_session": "accept_edits", "session": "dont_ask"}
EDIT_POLICY_CONFIG_ID = "edit_approval_policy"
# How the run panel names each mode, and says what it does.
EDIT_MODES = {
    "default": ("Ask every edit", "Hermes asks before each file edit (its default for editor chats)."),
    "accept_edits": ("Accept edits", "Edits inside this chat's folder ($HOME) and temp folders run unasked. "
                                     "Edits to .env files, SSH keys or anything in .git or .ssh still ask, "
                                     "as do edits anywhere else."),
    "dont_ask": ("Don't ask", "File edits run unasked in this session, except to .env files, SSH keys and "
                              "anything in .git or .ssh, which still ask."),
}


def edit_mode_event(mode: str) -> dict:
    """The session's edit approval mode, for the run panel."""
    name, note = EDIT_MODES.get(mode, (mode, ""))
    return {"event": "edit_mode", "data": {"mode": mode, "name": name, "note": note}}


def _edit_mode_from_options(options: Any) -> str | None:
    """The mode a config_option_update's edit approval picker shows, if any."""
    for option in options or []:
        option = getattr(option, "root", option)
        if getattr(option, "id", None) == EDIT_POLICY_CONFIG_ID:
            return EDIT_POLICY_MODES.get(str(getattr(option, "current_value", "") or ""))
    return None


def _plan_entries(update: Any) -> list[dict]:
    entries = []
    for entry in (getattr(update, "entries", None) or [])[:MAX_PLAN_ENTRIES]:
        content = _safe_text(getattr(entry, "content", ""), MAX_PLAN_ENTRY_CHARS)
        if content:
            entries.append({
                "content": content,
                "status": str(getattr(entry, "status", "") or "pending"),
                "priority": str(getattr(entry, "priority", "") or ""),
            })
    return entries


def serialize_acp_update(update: Any) -> dict | None:
    """Convert one ACP update to an SSE-ready event dictionary.

    Of the kinds Hermes v0.23 sends besides a turn's text and tool calls:
    - agent_thought_chunk: the model's reasoning, live (v0.23 asks for it on
      every session it attaches, gateway_server.py _request_live_reasoning).
    - plan: Hermes's todo list (its todo.updated), whole each time.
    - usage_update: how full the session's context window is.
    - current_mode_update / config_option_update: the session's edit
      approval mode (Default / Accept Edits / Don't Ask), changed here or by
      another surface. A config_option_update's other pickers (model, effort,
      service tier) are left alone: the run shows the model it was sent with.
    These are left out:
    - session_info_update (a new title): state.db has it too, and the chat
      lists re-render when a title there changes (routers/chat.py _list_key).
    - available_commands_update: web chat reads Hermes's command registry
      itself (hermes_command_catalog.py), which lists more than ACP's.
    - user_message_chunk: sent only when a resume replays history, which
      the chat shows from state.db.
    """
    update_type = getattr(update, "session_update", "")
    if update_type == "agent_thought_chunk":
        text = getattr(getattr(update, "content", None), "text", None)
        return {"event": "thought", "data": redact_sensitive_text(str(text))} if text else None
    if update_type == "plan":
        return {"event": "plan", "data": {"entries": _plan_entries(update)}}
    if update_type == "usage_update":
        size, used = getattr(update, "size", None), getattr(update, "used", None)
        if not isinstance(size, int) or size <= 0 or not isinstance(used, int):
            return None
        return {"event": "usage", "data": {"size": size, "used": max(0, used)}}
    if update_type == "current_mode_update":
        mode = str(getattr(update, "current_mode_id", "") or "")
        return edit_mode_event(mode) if mode else None
    if update_type == "config_option_update":
        mode = _edit_mode_from_options(getattr(update, "config_options", None))
        return edit_mode_event(mode) if mode else None
    if update_type in {"tool_call", "tool_call_update"}:
        is_start = update_type == "tool_call"
        data = {
            "id": str(getattr(update, "tool_call_id", "")),
            "title": redact_sensitive_text(
                getattr(update, "title", None) or ("Hermes tool" if is_start else "")
            ),
            "status": str(
                getattr(update, "status", None)
                or "in_progress"
            ),
            "detail": _timeline_detail(getattr(update, "content", None)),
            "locations": _locations(update),
        }
        # ACP update fields are optional: an update without a kind keeps the
        # kind its tool_call gave the row.
        kind = getattr(update, "kind", None)
        if is_start or kind:
            data["kind"] = str(kind or "other")
        return {"event": "tool_start" if is_start else "tool_update", "data": data}
    if update_type == "agent_message_chunk":
        text = getattr(getattr(update, "content", None), "text", None)
        if text:
            event = {"event": "message", "data": str(text)}
            # Hermes (v0.23) streams a turn's text with its message's id and
            # sends its own words (a command's answer, a notice) without one:
            # the bridge tells them apart by it (see chat.py session_update),
            # and the stream never sends it on.
            message_id = getattr(update, "message_id", None)
            if message_id:
                event["message_id"] = str(message_id)
            return event
    return None
