"""Which chats have replies the user hasn't seen, and which run elsewhere.

Only chats used in the dashboard are tracked: one gets a row in
dashboard.db's chat_session_reads when it is started or opened here, and its
seen_at moves on each time the user looks at it. It is unread while Hermes's
newest reply in state.db is later than that. A Discord chat never opened here
never lights up.

A chat Hermes compressed is one conversation across its segments: the page
may hold it by its first id while Past sessions lists its live tip, and
Hermes may rotate it again mid-turn into a segment never tracked here. So a
listed chat counts as seen up to the latest seen_at of any segment of its
chain (conversation_seen_times).
"""
import sqlite3
import time

from app.dashboard_db import get_dashboard_db_conn, get_dashboard_db_reader
from app.db import (
    StateDbUnavailable,
    live_messages_sql,
    query_state_db,
    read_state_db,
    shown_messages_sql,
    state_db_columns,
)
from app.services.sessions import compression_ancestors, conversation_lineage

# A reply stored within this of the moment the chat was looked at was seen:
# the browser's "done" and Hermes's own write of the reply race.
SEEN_SLACK_S = 2.0
# A chat whose last message is this recent, and isn't a finished reply, has
# a turn running in another surface (the CLI, the TUI, the desktop app).
ELSEWHERE_WINDOW_S = 120.0
# The finish reasons Hermes stores on an assistant row its turn goes on
# after: a tool call, Codex's incomplete answer it asks to continue, and the
# answer its stop gates hold back while they nudge the model on
# (agent/turn_stop_gates.py). Any other ends the turn: "stop", but also a
# truncated answer ("length", agent/turn_truncation.py), "content_filter" and
# "error".
UNFINISHED_REASONS = frozenset({
    "tool_calls", "incomplete",
    "verification_required", "verify_hook_continue", "kanban_terminal_required",
})


def mark_seen(session_id: str, at: float | None = None) -> None:
    """Track *session_id* and record that the user has seen it up to *at*."""
    if not session_id:
        return
    conn = get_dashboard_db_conn()
    try:
        conn.execute(
            """
            INSERT INTO chat_session_reads (session_id, seen_at) VALUES (?, ?)
            ON CONFLICT(session_id) DO UPDATE SET seen_at = MAX(seen_at, excluded.seen_at)
            """,
            (session_id, time.time() if at is None else at),
        )
        conn.commit()
    finally:
        conn.close()


# Past sessions can show up to sessions.MAX_SESSIONS_LISTED chats: their ids
# are asked about this many at a time, well under SQLite's bound on variables.
ID_CHUNK = 500


def _placeholders(ids: list[str]) -> str:
    return ",".join("?" for _ in ids)


def _chunks(ids: list[str]) -> list[list[str]]:
    return [ids[start:start + ID_CHUNK] for start in range(0, len(ids), ID_CHUNK)]


def seen_times(session_ids: list[str]) -> dict[str, float]:
    """seen_at of each tracked chat among *session_ids*."""
    if not session_ids:
        return {}
    conn = get_dashboard_db_reader()
    try:
        rows = [
            row for chunk in _chunks(list(session_ids)) for row in conn.execute(
                f"SELECT session_id, seen_at FROM chat_session_reads WHERE session_id IN ({_placeholders(chunk)})",
                chunk,
            ).fetchall()
        ]
    finally:
        conn.close()
    return {row["session_id"]: row["seen_at"] for row in rows}


def conversation_seen_times(session_ids: list[str]) -> dict[str, float]:
    """seen_at of each tracked chat among *session_ids* (Past sessions'
    rows), per conversation: the latest of its own and its earlier
    compression segments' (sessions.compression_ancestors). A branch or reset
    chat is one of its own, and takes none of its parent's."""
    if not session_ids:
        return {}
    ancestors = compression_ancestors(list(session_ids))
    segments = {sid: [sid, *ancestors.get(sid, [])] for sid in session_ids}
    seen = seen_times(sorted({segment for chain in segments.values() for segment in chain}))
    times = {sid: [seen[segment] for segment in chain if segment in seen] for sid, chain in segments.items()}
    return {sid: max(found) for sid, found in times.items() if found}


def _latest_replies(session_ids: list[str]) -> dict[str, float]:
    """When each chat's newest reply was stored, among the replies its
    transcript shows: not one /undo rewound, nor a hidden or model-only row,
    nor a compaction handoff (shown_messages_sql)."""
    shown = shown_messages_sql("messages")
    summary = "_compressed_summary = 0" if "_compressed_summary" in state_db_columns("messages") else "1"
    latest: dict[str, float] = {}
    for chunk in _chunks(session_ids):
        rows = query_state_db(
            f"""
            SELECT session_id, MAX(timestamp) AS at FROM messages
            WHERE session_id IN ({_placeholders(chunk)})
              AND role = 'assistant' AND COALESCE(content, '') != '' AND {shown} AND {summary}
            GROUP BY session_id
            """,
            tuple(chunk),
        )
        latest.update((row["session_id"], row["at"]) for row in rows)
    return latest


def unread_sessions(session_ids: list[str]) -> set[str]:
    """The tracked chats among *session_ids* with a reply the user hasn't seen."""
    try:
        seen = conversation_seen_times(session_ids)
        if not seen:
            return set()
        latest = _latest_replies(list(seen))
    except (StateDbUnavailable, sqlite3.Error):
        return set()
    return {sid for sid, at in latest.items() if at is not None and at > seen[sid] + SEEN_SLACK_S}


def active_elsewhere(session_ids: list[str], now: float | None = None) -> set[str]:
    """The chats among *session_ids* with a turn running outside the dashboard,
    judged by state.db alone: a message in the last ELSEWHERE_WINDOW_S that
    isn't a finished reply (a prompt, a tool call or its result)."""
    if not session_ids:
        return set()
    now = time.time() if now is None else now
    try:
        columns = state_db_columns("messages")
        finish = "m.finish_reason" if "finish_reason" in columns else "NULL"
        # The live transcript's last row: one /undo rewound, or compaction
        # archived, is no longer where the chat ends, nor is its handoff.
        last_live = live_messages_sql("messages")
        if "_compressed_summary" in columns:
            last_live += " AND _compressed_summary = 0"
        rows = [
            row for chunk in _chunks(list(session_ids)) for row in query_state_db(
                f"""
                SELECT m.session_id, m.role, m.tool_calls, {finish} AS finish_reason
                FROM messages m
                JOIN (
                    SELECT session_id, MAX(id) AS id FROM messages
                    WHERE session_id IN ({_placeholders(chunk)}) AND {last_live}
                    GROUP BY session_id
                ) AS last ON last.id = m.id
                WHERE m.timestamp > ?
                """,
                (*chunk, now - ELSEWHERE_WINDOW_S),
            )
        ]
    except (StateDbUnavailable, sqlite3.Error):
        return set()
    return {row["session_id"] for row in rows if not _is_finished_reply(row)}


def finished_since(session_id: str, since: float) -> bool:
    """Whether Hermes has finished a turn in the chat *session_id* since
    *since*: the last message it stored after then, anywhere in the chat's
    compression chain, is a finished reply. Hermes stores a compressed chat's
    turns at its live tip, also when the run itself filled the context and
    rotated it, and the page waits by the id it holds the chat by. Unlike
    active_elsewhere this has no time window, so a tool call that runs for an
    hour, or a turn whose prompt Hermes hasn't stored yet, is not finished."""
    if not session_id:
        return False
    try:
        finish = "finish_reason" if "finish_reason" in state_db_columns("messages") else "NULL"
        live = live_messages_sql("messages")

        def read(conn: sqlite3.Connection) -> list:
            lineage = conversation_lineage(session_id, conn)
            # Live rows only: a reply /undo rewound since is no answer.
            return conn.execute(
                f"""
                SELECT role, tool_calls, {finish} AS finish_reason FROM messages
                WHERE session_id IN ({_placeholders(lineage)}) AND timestamp > ? AND {live}
                ORDER BY id DESC LIMIT 1
                """,
                (*lineage, since),
            ).fetchall()

        rows = read_state_db(read)
    except (StateDbUnavailable, sqlite3.Error):
        return False
    return bool(rows) and _is_finished_reply(rows[0])


def newest_message(session_id: str) -> int | None:
    """The id of the last live message Hermes stored in the chat
    *session_id*, anywhere in its compression chain: another one once a turn
    ran there, or /undo took one back. None when it has none. Raises
    StateDbUnavailable or sqlite3.Error when state.db can't be read, which
    must not pass for "no message"."""
    live = live_messages_sql("messages")

    def read(conn: sqlite3.Connection) -> int | None:
        lineage = conversation_lineage(session_id, conn)
        return conn.execute(
            f"SELECT MAX(id) FROM messages WHERE session_id IN ({_placeholders(lineage)}) AND {live}", lineage,
        ).fetchone()[0]

    return read_state_db(read)


def _is_finished_reply(row: dict) -> bool:
    """An assistant row that ends its turn: no tool calls, and no finish
    reason the turn goes on after. Only "stop" counted, so a chat waiting on
    a truncated answer (finish_reason "length") waited forever."""
    if row["role"] != "assistant" or row["tool_calls"]:
        return False
    return row["finish_reason"] not in UNFINISHED_REASONS
