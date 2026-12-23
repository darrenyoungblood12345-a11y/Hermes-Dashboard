"""Dispatch daily-overview suggestion actions.

Each suggestion carries {action_type, action_payload}. The dashboard keeps
execution visible by opening Hermes Chat with the suggestion already submitted
instead of silently mutating state from the Home page. The hand-off carries a
token naming the suggestion, and the suggestion is marked done only once the
chat turn sent with that token completes, so a failed or never-sent hand-off
can be run again. While that turn runs (or waits) the suggestion is in
progress, and it is not handed off again. A prompt that comes without its
token (its chat was left meanwhile) is known by its text (find_handoff).
"""
import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import quote

from app.dashboard_db import get_dashboard_db_conn, get_dashboard_db_reader
from app.services.chat import live_handoffs

# How every version's example rows (dashboard_db.SEED_ROWS) start.
EXAMPLE_PREFIX = "Example entry:"
# The line every hand-off prompt opens with (build_chat_prompt).
PROMPT_OPENING = "Do this Daily Overview suggestion now in this chat."


def is_example_summary(summary: str | None) -> bool:
    """Whether a daily_overview row is a seeded example, whose suggestions are
    display-only. Told by how its text starts, not by today's seed texts: a
    store keeps the rows an older version seeded, and nothing else marks them."""
    return (summary or "").startswith(EXAMPLE_PREFIX)


def parse_suggestions(raw: str | None) -> list[dict]:
    """suggestions_json as written by the retrospective job; tolerate empty or
    malformed values (a bad row used to 500 the whole Daily Overview card)."""
    try:
        suggestions = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(suggestions, list):
        return []
    return [s for s in suggestions if isinstance(s, dict)]


def get_suggestion(date: str, index: int) -> dict | None:
    conn = get_dashboard_db_reader()
    try:
        row = conn.execute(
            "SELECT summary, suggestions_json FROM daily_overview WHERE date = ?", (date,)
        ).fetchone()
    finally:
        conn.close()
    if row is None or is_example_summary(row["summary"]):
        return None  # placeholder rows are display-only
    suggestions = parse_suggestions(row["suggestions_json"])
    if index < 0 or index >= len(suggestions):
        return None
    return suggestions[index]


def suggestion_fingerprint(suggestion: dict) -> str:
    """Stable identity for a suggestion at a date/index.

    The date + index identifies the UI slot, while this hash prevents an old
    click from marking a newly-regenerated different suggestion as done.
    """
    payload = json.dumps(suggestion or {}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def is_suggestion_done(date: str, index: int, suggestion: dict | None) -> bool:
    if suggestion is None:
        return False
    return _is_done(date, index, suggestion_fingerprint(suggestion))


def _is_done(date: str, index: int, fingerprint: str) -> bool:
    conn = get_dashboard_db_reader()
    try:
        row = conn.execute(
            """
            SELECT 1 FROM daily_overview_actions
            WHERE date = ? AND suggestion_index = ? AND suggestion_hash = ?
            LIMIT 1
            """,
            (date, index, fingerprint),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def mark_suggestion_done(date: str, index: int, suggestion: dict) -> None:
    conn = get_dashboard_db_conn()
    try:
        conn.execute(
            """
            INSERT OR IGNORE INTO daily_overview_actions
                (date, suggestion_index, suggestion_hash, completed_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                date,
                index,
                suggestion_fingerprint(suggestion),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def build_chat_prompt(suggestion: dict) -> str:
    """Build the exact message auto-submitted when a DO IT button is clicked."""
    action_type = suggestion.get("action_type") or "start_chat"
    payload = suggestion.get("action_payload") or {}
    text = suggestion.get("text") or ""

    parts = [
        PROMPT_OPENING,
        "Keep the work visible here: use tools when useful, ask me only if the action is unsafe or genuinely ambiguous, and report what you did.",
        f"Suggestion: {text}",
        f"Action type: {action_type}",
    ]
    if payload:
        parts.append("Action payload:\n```json\n" + json.dumps(payload, indent=2, sort_keys=True) + "\n```")
    return "\n\n".join(parts)


def is_handoff_prompt(text: str) -> bool:
    """Whether *text* opens as every hand-off prompt does, with PROMPT_OPENING
    as a line of its own. A message that quotes that line further down, or
    goes on after it on the same line, is the user's own."""
    return text.strip().split("\n", 1)[0].rstrip() == PROMPT_OPENING


def find_handoff(text: str) -> tuple[str, int, dict] | None:
    """(date, index, suggestion) of the stored suggestion whose hand-off
    prompt *text* is, for a prompt that came without its token; None when
    none has it (it was rewritten since, or the text was edited). Of the same
    suggestion on several days it is the newest: done there, it must not run
    again as an older day's."""
    from app.services.autosend import is_handoff_text

    conn = get_dashboard_db_reader()
    try:
        rows = conn.execute("SELECT date, summary, suggestions_json FROM daily_overview ORDER BY date DESC").fetchall()
    finally:
        conn.close()
    return next((
        (row["date"], index, suggestion)
        for row in rows if not is_example_summary(row["summary"])
        for index, suggestion in enumerate(parse_suggestions(row["suggestions_json"]))
        if is_handoff_text(text, suggestion)
    ), None)


def handoff_token(date: str, index: int, suggestion: dict) -> str:
    """Name the suggestion a chat hand-off is for: "date:index:fingerprint"."""
    return f"{date}:{index}:{suggestion_fingerprint(suggestion)}"


def is_handoff_running(date: str, index: int, suggestion: dict) -> bool:
    """True while a chat turn handed this suggestion is running or queued."""
    return handoff_token(date, index, suggestion) in live_handoffs()


def _parse_handoff_token(token: str) -> tuple[str, int, str] | None:
    """(date, index, fingerprint) of a hand-off token, None when malformed."""
    date, _, rest = (token or "").partition(":")
    index, _, fingerprint = rest.partition(":")
    if not index.isdecimal():
        return None
    return date, int(index), fingerprint


def resolve_handoff(token: str) -> tuple[str, int, dict] | None:
    """(date, index, suggestion) for a hand-off token, or None when the token
    is malformed or that suggestion has since been regenerated."""
    parsed = _parse_handoff_token(token)
    if parsed is None:
        return None
    date, index, fingerprint = parsed
    suggestion = get_suggestion(date, index)
    if suggestion is None or suggestion_fingerprint(suggestion) != fingerprint:
        return None
    return date, index, suggestion


def is_handoff_done(token: str) -> bool:
    """True once the suggestion a hand-off token names is done: a suggestion
    runs once, so no turn may carry its hand-off out again (a Retry of an
    attempt that failed before another one completed it)."""
    parsed = _parse_handoff_token(token)
    return parsed is not None and _is_done(*parsed)


def chat_handoff_url(suggestion: dict, token: str) -> str:
    """Return a Hermes Chat URL that opens and auto-submits the suggestion."""
    from app.services.autosend import handoff_signature

    prompt = build_chat_prompt(suggestion)
    return (
        f"/hermes?prefill={quote(prompt)}&autosend=1&source=daily-overview"
        f"&daily_action={quote(token)}&sig={handoff_signature(prompt, token)}"
    )


def dispatch(date: str, index: int, suggestion: dict) -> dict:
    return {
        "ok": True,
        "kind": "redirect",
        "label": "Opening chat…",
        "href": chat_handoff_url(suggestion, handoff_token(date, index, suggestion)),
    }
