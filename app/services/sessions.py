"""Chat session history from state.db (read-only)."""
import json
import re
import sqlite3
from datetime import datetime, timezone

from app.db import (
    NON_CHAT_SOURCES,
    StateDbUnavailable,
    delegated_session_sql,
    json_marker_sql,
    query_state_db,
    read_state_db,
    shown_messages_sql,
    state_db_columns,
    visible_sessions_sql,
)
from app.markdown import render_chat_markdown, render_hermes_markdown
from app.services.chat_files import FILE_NOTE, message_label, render_reply, split_user_message, strip_trailers
from app.services import hermes_sessions
from app.services.chat_events import execute_code_result_detail, tool_result_detail
from app.services.chat_redaction import redact_sensitive_text
from app.services.model import friendly_model_name, friendly_provider_name
from app.services.projects import chat_bubble_text, visible_chat_text
from app.services.reasoning import DEFAULT_EFFORT

# Hermes's gateway owns every local chat: the dashboard's (acp), the CLI's,
# the TUI's and the desktop app's. It stores new ones as source "local", with
# the surface that started the chat in created_source, and continues any of
# them through session.resume, the same call `hermes --resume` makes (the
# dashboard's ACP resume_session goes through it). Messaging chats (Discord,
# Telegram, ...) belong to their platform's route, so they stay view-only, and
# so does a finite `chat -q` run ("oneshot"): every Hermes picker hides it as
# no conversation to continue (gateway/session_policy.py).
RESUMABLE_SESSION_SOURCES = frozenset({"local", "acp", "cli", "tui", "gui", "desktop"})
# How a surface is named in the session list.
SURFACE_LABELS = {"acp": "dashboard", "gui": "desktop"}
# Past sessions shows this many chats at first, and this many more per "Show
# older chats", up to MAX_SESSIONS_LISTED.
SESSIONS_PAGE = 30
MAX_SESSIONS_LISTED = 1000
# The end reasons that end a reset segment (hermes_state_common._RESET_END_REASONS):
# its child is a conversation of its own, not a continuation.
_RESET_END_REASONS = ("session_reset", "session_switch", "idle", "daily", "suspended", "resume_pending_expired")
# Where the gateway keeps a local chat's receipt, with the reset segments of
# its conversation in "lineage" (hermes_state_local.POLICY_PREFIX).
_LOCAL_POLICY_PREFIX = "gateway.local_policy.v1:"
# How far a compression chain is followed to its live tip
# (hermes_state_compression._CHAIN_CAP): real chains run ~180 segments deep,
# which a bound of 100 left on a stale middle segment (#125041).
_CHAIN_CAP = 1000
# How many segments back from its tip a transcript reads, as a resume shows
# it (hermes_state_messages._resume_lineage_ids).
_DISPLAY_LINEAGE = 100


def session_surface(source: str | None, created_source: str | None = None) -> str:
    """The surface a chat was started from ("dashboard", "cli", "discord", ...)."""
    surface = created_source if source == "local" and created_source else (source or "")
    return SURFACE_LABELS.get(surface, surface)


def is_resumable(source: str | None) -> bool:
    """Whether the dashboard can continue a session stored with *source*."""
    return source in RESUMABLE_SESSION_SOURCES


def _local_time(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone()


def _short_ts(epoch: float) -> str:
    return _local_time(epoch).strftime("%m-%d %H:%M")


def list_chat_sessions(limit: int = SESSIONS_PAGE, query: str = "") -> list[dict]:
    """The chats to pick from, newest activity first, *limit* of them.

    Listed as Hermes's CLI lists them (hermes_sessions), or by the
    dashboard's own query when that list isn't available. A search (*query*:
    words in the chat's title or in what was said in it) always uses the
    dashboard's query: Hermes's list matches titles only."""
    query = " ".join(query.split())
    rows = None if query else hermes_sessions.list_sessions(limit)
    if rows is None:
        try:
            rows = _chat_session_rows(limit, query)
        except StateDbUnavailable:
            return []  # fresh install: no sessions yet
    return [_session_row(r) for r in rows]


def _session_row(r: dict) -> dict:
    last_active = r.get("last_active_at") or r.get("last_active") or r.get("started_at") or 0
    return {
        "id": r["id"],
        "title": session_title(r),
        "when": _short_ts(float(last_active)),
        "last_active": float(last_active),
        "source": session_surface(r.get("source"), r.get("created_source")),
        "resumable": is_resumable(r.get("source")),
        "message_count": r.get("message_count") or 0,
    }


def session_title(r: dict) -> str:
    """What a chat is called in Past sessions: its title, else what the user
    first said in it, else "Untitled chat · <the day it started>". Never its
    raw id, which reads as nothing."""
    for name in ("title", "display_name", "preview"):
        raw = str(r.get(name) or "")
        # A chat's first words, on one line and cut short: the files sent
        # with them (chat_files.py) may be cut mid-block.
        text = " ".join(strip_trailers(user_visible_text(raw), cut=True).split())
        if not text:
            # A chat that started with files alone is named after them.
            text = " ".join(message_label(chat_bubble_text(raw)).split())
        if text and not _is_internal_user_text(text):
            # A chat that starts with a notice of Hermes's is named after it.
            return (redact_sensitive_text(text) if _is_hermes_notice(text) else text)[:60]
    started = r.get("started_at") or r.get("last_active_at") or r.get("last_active")
    if not started:
        return "Untitled chat"
    day = _local_time(float(started))
    return f"Untitled chat · {day:%b} {day.day}"


def get_session_source(session_id: str) -> str | None:
    """The stored source of a session ("local", "acp", "discord", ...), None if unknown."""
    try:
        rows = query_state_db(
            "SELECT source FROM sessions WHERE id = ? LIMIT 1", (session_id,)
        )
    except StateDbUnavailable:
        return None
    return rows[0]["source"] if rows else None


def get_session_label(session_id: str, source: str | None) -> str:
    """The surface a session was started from, as the session list names it:
    a gateway-owned ("local") chat keeps it in created_source."""
    if source != "local":
        return session_surface(source)
    try:
        if "created_source" not in state_db_columns("sessions"):
            return session_surface(source)
        rows = query_state_db(
            "SELECT created_source FROM sessions WHERE id = ? LIMIT 1", (session_id,)
        )
    except (StateDbUnavailable, sqlite3.Error):
        return session_surface(source)
    return session_surface(source, rows[0]["created_source"] if rows else None)


# ---- Which sessions are chats, and which sessions one chat spans ----

def _sql_strings(values) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _fork_sql(alias: str, columns: set[str]) -> str:
    """True for a child session that is a conversation of its own, not its
    parent's continuation: a /branch copy or a reset segment, by the marker
    Hermes stores or the end of the parent before it had them
    (hermes_state_common._BRANCH_CHILD_SQL, _RESET_CHILD_SQL)."""
    forks = []
    if "model_config" in columns:
        forks += [
            f"{json_marker_sql(f'{alias}.model_config', '$._branched_from')} IS NOT NULL",
            f"{json_marker_sql(f'{alias}.model_config', '$._reset_from')} IS NOT NULL",
        ]
    if {"end_reason", "ended_at"} <= columns:
        forks.append(
            f"EXISTS (SELECT 1 FROM sessions p WHERE p.id = {alias}.parent_session_id"
            f" AND p.end_reason = 'branched' AND {alias}.started_at >= p.ended_at)"
        )
    if {"end_reason", "session_key"} <= columns:
        forks.append(
            f"EXISTS (SELECT 1 FROM sessions p WHERE p.id = {alias}.parent_session_id"
            f" AND p.end_reason IN ({_sql_strings(_RESET_END_REASONS)})"
            f" AND COALESCE({alias}.session_key, '') != '' AND {alias}.session_key = p.session_key)"
        )
    return "(" + " OR ".join(forks) + ")" if forks else "0"


def _continuation_sql(child: str, columns: set[str]) -> str:
    """For a child of a session that ended in compression: true when it is
    that conversation's continuation, not a branch, reset segment, subagent
    or tool run started from it (hermes_state_compression._CHAIN_STEP_SQL)."""
    return (
        f"NOT {_fork_sql(child, columns)} AND NOT ({delegated_session_sql(child)})"
        f" AND COALESCE({child}.source, '') != 'tool'"
    )


def _continuation_of_parent_sql(child: str, parent: str, columns: set[str]) -> str:
    """For a child of a session that ended in compression: true when it is
    that conversation's continuation, by the markers bound to the parent's
    id (hermes_state_messages._is_explicit_fork_child_row, which a resume's
    transcript walks back by). A continuation inherits its parent's
    model_config, so a branch or reset chat compressed by a worker carries
    the _branched_from or _reset_from of the chat it was forked from; only a
    marker naming this parent makes it a fork of it."""
    clauses = [f"COALESCE({child}.source, '') != 'tool'"]
    if "model_config" in columns:
        clauses += [
            f"COALESCE({json_marker_sql(f'{child}.model_config', f'$.{marker}')}, '') != {parent}.id"
            for marker in ("_branched_from", "_delegate_from", "_reset_from")
        ]
    return " AND ".join(clauses)


def _next_segment_sql(parent: str, columns: set[str]) -> str:
    """The id of the segment that continues *parent* (an SQL expression for a
    session that ended in compression), or NULL: one child, as Hermes walks a
    chain to its live tip (hermes_state_compression._CHAIN_STEP_SQL). A child
    that itself ended in compression comes first, then a live one, then the
    one with the latest activity: a stale websocket can leave a closed
    sibling (ws_orphan_reap) started after the real continuation, and by
    started_at alone that sibling was the chat's tip, hiding its newest turns."""
    order = []
    if "ended_at" in columns:
        order.append(
            "CASE WHEN child.end_reason = 'compression' THEN 0 WHEN child.ended_at IS NULL THEN 1 ELSE 2 END"
        )
    # Its last activity: the later of last_activity_at and its last message
    # (Hermes's _sql_session_last_active), else when it started.
    activity = "(SELECT MAX(m.timestamp) FROM messages AS m WHERE m.session_id = child.id)"
    if "last_activity_at" in columns:
        activity = f"(SELECT MAX(v) FROM (SELECT child.last_activity_at AS v UNION ALL SELECT {activity}))"
    order += [f"COALESCE({activity}, child.started_at) DESC", "child.started_at DESC", "child.id DESC"]
    return (
        f"(SELECT child.id FROM sessions AS child WHERE child.parent_session_id = {parent}"
        f" AND {_continuation_sql('child', columns)} ORDER BY {', '.join(order)} LIMIT 1)"
    )


def continuation_segment_sql(alias: str = "sessions") -> str:
    """True for a session that only continues another chat after Hermes
    compressed it into a new segment: that chat's, not one of its own
    (Activity folds it into its chat as Past sessions does). "0" for a
    state.db without the columns."""
    columns = state_db_columns("sessions")
    if not {"parent_session_id", "end_reason"} <= columns:
        return "0"
    return (
        f"({alias}.parent_session_id IS NOT NULL AND EXISTS (SELECT 1 FROM sessions AS cp"
        f" WHERE cp.id = {alias}.parent_session_id AND cp.end_reason = 'compression')"
        f" AND {_continuation_sql(alias, columns)})"
    )


def _conversation_start_sql(alias: str, columns: set[str]) -> str:
    """The sessions Past sessions lists a chat by: not background work (cron,
    subagent, kanban, curator, batch, tool and one-shot runs, or a subagent
    that kept its parent's source), not archived or hidden, and not the
    continuation of another (it is listed as the chat it continues). As
    Hermes's own picker (hermes_state_sessions._session_filter_where)."""
    clauses = [
        f"{alias}.source NOT IN ({_sql_strings(NON_CHAT_SOURCES)})",
        visible_sessions_sql(alias),
        f"NOT ({delegated_session_sql(alias)})",
    ]
    if "archived" in columns:
        clauses.append(f"COALESCE({alias}.archived, 0) = 0")
    if "parent_session_id" in columns:
        clauses.append(f"({alias}.parent_session_id IS NULL OR {_fork_sql(alias, columns)})")
    return " AND ".join(clauses)


def _superseded_reset_segments() -> set[str]:
    """The earlier segments of local chats reset in place: the gateway keeps
    such a chat as one conversation whose receipt lists every segment, and
    lists it by its newest (hermes_state_local.local_lineage_index)."""
    try:
        if not {"key", "value"} <= state_db_columns("state_meta"):
            return set()
        receipts = query_state_db(
            "SELECT value FROM state_meta WHERE key GLOB ? AND json_valid(value)"
            " AND json_array_length(value, '$.lineage') > 1",
            (_LOCAL_POLICY_PREFIX + "*",),
        )
    except sqlite3.Error:
        return set()
    lineages = []
    for receipt in receipts:
        value = json.loads(receipt["value"])
        lineage = value.get("lineage") if isinstance(value, dict) else None
        if isinstance(lineage, list) and all(isinstance(sid, str) for sid in lineage):
            lineages.append(lineage)
    ids = sorted({sid for lineage in lineages for sid in lineage})
    if not ids:
        return set()
    ended = {
        row["id"]: row["end_reason"]
        for row in query_state_db(
            "SELECT id, end_reason FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
    }
    superseded = set()
    for lineage in lineages:
        starts = [sid for i, sid in enumerate(lineage) if i == 0 or ended.get(lineage[i - 1]) == "session_reset"]
        superseded.update(starts[:-1])
    return superseded


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _chat_session_rows(limit: int, query: str = "") -> list[dict]:
    """The chats, newest activity first, by the dashboard's own query: one
    row per conversation, a compression chain listed by its live tip (where
    Hermes stores its newest turns, and the id Hermes's list shows) and dated
    by its last message anywhere in the chain. Hermes leaves
    sessions.last_activity_at empty for ACP sessions, so the last stored
    message tells when a chat was last active. A *query* keeps the chats
    whose title, id, or any message shown in them contains it."""
    columns = state_db_columns("sessions")
    if {"parent_session_id", "end_reason"} <= columns:
        # One continuation per segment, the one Hermes walks to (a dead end
        # is a NULL id, which no later step joins).
        continuations = f"""
            UNION ALL
            SELECT chain.root_id, {_next_segment_sql("parent.id", columns)}, chain.depth + 1
            FROM chain
            JOIN sessions AS parent ON parent.id = chain.cur_id AND parent.end_reason = 'compression'
            WHERE chain.depth < {_CHAIN_CAP}"""
    else:
        continuations = ""
    shown = shown_messages_sql("m")
    message_columns = state_db_columns("messages")
    not_summary = "COALESCE(m._compressed_summary, 0) = 0" if "_compressed_summary" in message_columns else "1"
    params: list = []
    matched = ""
    filters = ["tip.message_count > 0"]
    if query:
        like = _like(query)
        matched = f""",
        matched AS (
            SELECT chain.root_id FROM chain WHERE chain.cur_id LIKE ? ESCAPE '\\'
            UNION
            SELECT chain.root_id FROM chain JOIN messages AS m ON m.session_id = chain.cur_id
            WHERE m.role IN ('user', 'assistant') AND {shown}
              AND replace(m.content, ?, '') LIKE ? ESCAPE '\\'
        )"""
        # Every message sent from here ends with the same note to Hermes
        # (chat_files.FILE_NOTE): its words are in no chat's conversation.
        params += [like, FILE_NOTE, like]
        filters.append(
            "(COALESCE(tip.title, root.title, '') LIKE ? ESCAPE '\\'"
            " OR COALESCE(tip.display_name, root.display_name, '') LIKE ? ESCAPE '\\'"
            " OR conversation.root_id IN (SELECT root_id FROM matched))"
        )
        params_after = [like, like]
    else:
        params_after = []
    superseded = _superseded_reset_segments()
    if superseded:
        filters.append("conversation.root_id NOT IN (SELECT value FROM json_each(?))")
        params_after.append(json.dumps(sorted(superseded)))
    created = "tip.created_source" if "created_source" in columns else "NULL"
    return query_state_db(
        f"""
        WITH RECURSIVE chain(root_id, cur_id, depth) AS (
            SELECT s.id, s.id, 0 FROM sessions AS s WHERE {_conversation_start_sql("s", columns)}
            {continuations}
        ),
        last_message AS (
            SELECT session_id, MAX(timestamp) AS at FROM messages GROUP BY session_id
        ),
        ranked AS (
            SELECT chain.root_id, chain.cur_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY chain.root_id ORDER BY chain.depth DESC, seg.started_at DESC, seg.id DESC
                   ) AS tip_rank,
                   MAX(COALESCE(last_message.at, seg.started_at)) OVER (PARTITION BY chain.root_id) AS last_active_at
            FROM chain
            JOIN sessions AS seg ON seg.id = chain.cur_id
            LEFT JOIN last_message ON last_message.session_id = chain.cur_id
        ),
        conversation AS (
            SELECT root_id, cur_id AS tip_id, last_active_at FROM ranked WHERE tip_rank = 1
        ){matched}
        SELECT tip.id, tip.source, {created} AS created_source, tip.message_count,
               conversation.last_active_at, root.started_at,
               COALESCE(tip.title, root.title) AS title,
               COALESCE(tip.display_name, root.display_name) AS display_name,
               (SELECT substr(m.content, 1, 20000) FROM messages AS m
                WHERE m.session_id = root.id AND m.role = 'user' AND m.content IS NOT NULL
                  AND {shown} AND {not_summary}
                ORDER BY m.timestamp, m.id LIMIT 1) AS preview
        FROM conversation
        JOIN sessions AS root ON root.id = conversation.root_id
        JOIN sessions AS tip ON tip.id = conversation.tip_id
        WHERE {" AND ".join(filters)}
        ORDER BY conversation.last_active_at DESC, root.started_at DESC, root.id DESC
        LIMIT ?
        """,
        (*params, *params_after, limit),
    )


def conversation_lineage(session_id: str, conn: sqlite3.Connection | None = None) -> list[str]:
    """The sessions one chat's transcript spans, oldest first: from the root
    of *session_id*'s compression chain (at most _DISPLAY_LINEAGE segments
    back) to its live tip, whichever of them it is. Hermes resumes any of
    them as the same conversation and stores its newest turns at the tip
    (hermes_state_messages.resolve_resume_session_id and
    _resume_lineage_ids); a branch, reset segment or subagent run started
    from one is a chat of its own. Read on *conn* when given, else on one
    connection of its own."""
    columns = state_db_columns("sessions")
    if not {"parent_session_id", "end_reason"} <= columns:
        return [session_id]
    if conn is None:
        return read_state_db(lambda own: conversation_lineage(session_id, own))
    # Forward to the live tip as Hermes walks a chain (_CHAIN_STEP_SQL, up to
    # _CHAIN_CAP segments), then back from it as a resume reads the
    # transcript (_resume_lineage_ids: markers bound to the parent, at most
    # _DISPLAY_LINEAGE segments).
    step = (
        f"SELECT {_next_segment_sql('parent.id', columns)} AS id FROM sessions AS parent"
        " WHERE parent.id = ? AND parent.end_reason = 'compression'"
    )
    tip, seen = session_id, {session_id}
    for _ in range(_CHAIN_CAP):
        row = conn.execute(step, (tip,)).fetchone()
        if row is None or not row["id"] or row["id"] in seen:
            break
        tip = row["id"]
        seen.add(tip)
    back = (
        "SELECT parent.id FROM sessions AS child JOIN sessions AS parent ON parent.id = child.parent_session_id"
        " WHERE child.id = ? AND parent.end_reason = 'compression'"
        f" AND {_continuation_of_parent_sql('child', 'parent', columns)}"
    )
    lineage = [tip]
    while len(lineage) < _DISPLAY_LINEAGE:
        row = conn.execute(back, (lineage[-1],)).fetchone()
        if row is None or row["id"] in lineage:
            break
        lineage.append(row["id"])
    return lineage[::-1]


def compression_ancestors(session_ids: list[str]) -> dict[str, list[str]]:
    """The earlier segments of each of *session_ids*' compression chains,
    nearest first, walked back as a resume reads a transcript
    (conversation_lineage): {id: [its parent, that one's parent, ...]} for
    the ids that continue another segment. One read for all of them."""
    columns = state_db_columns("sessions")
    if not session_ids or not {"parent_session_id", "end_reason"} <= columns:
        return {}
    rows = query_state_db(
        f"""
        WITH RECURSIVE up(listed, cur, depth) AS (
            SELECT value, value, 0 FROM json_each(?)
            UNION ALL
            SELECT up.listed, parent.id, up.depth + 1
            FROM up
            JOIN sessions AS child ON child.id = up.cur
            JOIN sessions AS parent ON parent.id = child.parent_session_id AND parent.end_reason = 'compression'
            WHERE up.depth < {_CHAIN_CAP} AND {_continuation_of_parent_sql("child", "parent", columns)}
        )
        SELECT listed, cur FROM up WHERE depth > 0 ORDER BY listed, depth
        """,
        (json.dumps(sorted(set(session_ids))),),
    )
    ancestors: dict[str, list[str]] = {}
    for row in rows:
        ancestors.setdefault(row["listed"], []).append(row["cur"])
    return ancestors


def listed_rows_of_chat(chat_id: str, listed_ids: list[str]) -> list[str]:
    """Which of Past sessions' rows (*listed_ids*) show the chat *chat_id*
    the page holds: its own, or the live tip of its compression chain, which
    is how a chat started or reopened here by its first id is listed."""
    if not chat_id:
        return []
    if chat_id in listed_ids:
        return [chat_id]
    try:
        lineage = set(conversation_lineage(chat_id))
    except (StateDbUnavailable, sqlite3.Error):
        return []
    return [sid for sid in listed_ids if sid in lineage]


# ---- Hermes's display set: what a transcript shows of the stored rows ----

def _row_identity(row: dict) -> tuple:
    """Which logical message a stored row is a copy of (Hermes's display
    dedupe key, hermes_state_messages._display_dedupe_key): compaction copies
    a message forward with the same role, body and timestamp. A tool-calling
    reply is known by its calls' ids, as a prune may shorten their arguments
    in a carried copy. The body is compared by its length and ends, which is
    as exact for copies and needs no full read of every row."""
    if row["role"] == "assistant":
        calls = _json_value(row.get("tool_calls"), [])
        ids = tuple(
            str(call.get("call_id") or call.get("id") or "") for call in calls if isinstance(call, dict)
        ) if isinstance(calls, list) else ()
        if ids and all(ids):
            return ("assistant", None, row["timestamp"], row.get("tool_call_id"), ids, row.get("tool_name"))
    body = (row.get("content_length"), row.get("content_head"), row.get("content_tail"))
    return (row["role"], body, row["timestamp"], row.get("tool_call_id"), row.get("tool_calls"), row.get("tool_name"))


def display_rows(rows: list[dict]) -> list[dict]:
    """The rows a transcript shows, one per logical message, from every row
    of its sessions in id order (Hermes's _dedupe_display_generations with
    drop_removed, which every display read of it shares):

    - In-place compaction archives a chat's rows (active = 0, compacted = 1)
      and stores the compacted set again as live rows: each message shows
      once, as its live copy where there is one, at its first copy's place.
    - A rewound row (active = 0, compacted = 0: /undo, or the original a
      carried copy superseded) is never shown, and a message whose newest
      copy is rewound isn't either.
    - A summary carrier is a copy of the first row with its message_uid.
    - A carried, shortened copy of an archived tool result is left out for
      the original (hermes_state_compaction_display).
    - Model-only rows (micro-compaction's merges) are never shown.
    - A micro-compaction merge also stands for the rows it absorbed
      (absorbed_message_uids): when it is rewound, so are they.
    """
    chosen: dict[tuple, dict] = {}
    first_at: dict[tuple, int] = {}
    identities: dict[tuple, list] = {}
    removed: dict[object, bool] = {}
    first_by_uid: dict[str, tuple] = {}
    archived_tools: set[tuple] = set()
    for position, row in enumerate(rows):
        gone = not row.get("active", 1) and not row.get("compacted", 0)
        key = _row_identity(row)
        uid = row.get("message_uid")
        copies = [key, *(("uid", copy) for copy in (uid, *_uid_list(row.get("absorbed_message_uids"))) if copy)]
        for copy in copies:
            removed[copy] = gone
        if gone or row.get("model_only"):
            continue
        if row["role"] == "tool" and uid:
            owner = (row.get("session_id"), uid, row["timestamp"])
            if owner in archived_tools:
                continue
            if not row.get("active", 1):
                archived_tools.add(owner)
        if uid:
            if row.get("is_summary"):
                key = first_by_uid.get(uid, key)
            else:
                first_by_uid.setdefault(uid, key)
        current = chosen.get(key)
        if current is None or (row.get("active", 1), position) > (current.get("active", 1), current["_position"]):
            chosen[key] = {**row, "_position": position}
            identities[key] = copies
        first_at.setdefault(key, position)
    keys = sorted(chosen, key=first_at.__getitem__)
    return [chosen[key] for key in keys if not any(removed.get(copy) for copy in identities[key])]


def _uid_list(value: object) -> list[str]:
    """A stored uid list (JSON text) as its non-empty strings, in order
    (hermes_state_identity._uid_list); [] for anything else."""
    values = _json_value(value, [])
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(item for item in values if isinstance(item, str) and item))


def _message_columns_sql(columns: set[str]) -> str:
    """The display-set columns of messages, NULL or a default where an older
    state.db lacks one."""
    def column(name: str, fallback: str = "NULL") -> str:
        return f"{name}" if name in columns else f"{fallback} AS {name}"

    model_only = (
        f"COALESCE({json_marker_sql('display_metadata', '$.model_only')}, 0) AS model_only"
        if "display_metadata" in columns else "0 AS model_only"
    )
    summary = "_compressed_summary AS is_summary" if "_compressed_summary" in columns else "0 AS is_summary"
    # The closing row of a turn that was stopped (Hermes marks it, shown or
    # hidden: agent/message_sanitization.close_interrupted_tool_sequence).
    interrupted = (
        f"COALESCE({json_marker_sql('display_metadata', '$.interrupted')}, 0) AS interrupted"
        if "display_metadata" in columns else "0 AS interrupted"
    )
    return ", ".join([
        column("active", "1"), column("compacted", "0"), column("message_uid"), column("display_kind"),
        column("absorbed_message_uids"), model_only, summary, interrupted,
    ])


def _read_display_rows(session_id: str, limit: int, before: float | None) -> tuple[list[str], list[dict]]:
    """(the chat's sessions, its newest *limit* shown rows in order), read in
    one go: first which rows show (by their identities alone), then the full
    rows of those, so a long chat's every tool output is never read."""
    columns = state_db_columns("messages")
    flags = _message_columns_sql(columns)
    full = ", display_metadata" if "display_metadata" in columns else ", NULL AS display_metadata"

    def read(conn: sqlite3.Connection):
        lineage = conversation_lineage(session_id, conn)
        marks = ",".join("?" for _ in lineage)
        light = [dict(row) for row in conn.execute(
            f"""SELECT id, session_id, role, timestamp, tool_call_id, tool_name, tool_calls,
                       length(content) AS content_length, substr(content, 1, 200) AS content_head,
                       substr(content, -200) AS content_tail, {flags}
                FROM messages
                WHERE session_id IN ({marks}) AND role IN ('user', 'assistant', 'tool')
                  AND (? IS NULL OR timestamp < ?)
                ORDER BY id""",
            (*lineage, before, before),
        ).fetchall()]
        _key_user_carriers_by_their_message(conn, light)
        # A hidden row shows only as the mark of a stopped turn it closes.
        shown = [
            row for row in display_rows(light) if row.get("display_kind") != "hidden" or row.get("interrupted")
        ][-limit:]
        ids = [row["id"] for row in shown]
        full_rows: dict[int, dict] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            full_rows.update((row["id"], dict(row)) for row in conn.execute(
                f"""SELECT id, role, content, tool_calls, tool_call_id, tool_name, timestamp, {flags}{full}
                    FROM messages WHERE id IN ({",".join("?" for _ in chunk)})""",
                chunk,
            ).fetchall())
        return lineage, [full_rows[row_id] for row_id in ids if row_id in full_rows]

    return read_state_db(read)


def _key_user_carriers_by_their_message(conn: sqlite3.Connection, light: list[dict]) -> None:
    """Give each user row that carries a compaction handoff the identity of
    the message it carries, as Hermes keys it (_display_dedupe_key, by
    split_user_originated_turn), flag or no flag: it is a copy of that
    message, shown once. Keyed by its whole text, a carrier Hermes stored
    without _compressed_summary showed the user's message twice. Only these
    rows (few) are read in full."""
    carriers = {
        row["id"]: row for row in light
        if row["role"] == "user" and str(row.get("content_head") or "").lstrip().startswith(_USER_CARRIER_HEADS)
    }
    ids = list(carriers)
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for row_id, content in conn.execute(
            f"SELECT id, content FROM messages WHERE id IN ({','.join('?' for _ in chunk)})", chunk,
        ).fetchall():
            text = _carrier_message_text(str(content or ""))
            if text:
                carriers[row_id].update(content_length=len(text), content_head=text[:200], content_tail=text[-200:])


def latest_replies(session_id: str, limit: int = 10) -> list[str]:
    """The chat's newest *limit* replies Hermes shows, newest first, the
    compacted part of the chat and its earlier compression segments
    included: "Save plan from chat" finds a plan wherever the chat shows it."""
    _lineage, rows = _read_display_rows(session_id, 300, None)
    replies = [row["content"] for row in rows if row["role"] == "assistant" and row.get("content")]
    return [_shown_assistant_text(text) for text in reversed(replies)][:limit]


# ---- What Hermes's own surfaces show of a stored row ----

# Hermes's compaction handoff (agent/context_compressor.py): a summary row,
# or a summary folded into a carried row, which then keeps its own text
# before the delimiter (an assistant reply) or after the end marker (a user
# message). Its model-facing preamble ends in "avoid repeating it:" in
# every wording Hermes has shipped (SUMMARY_PREFIX, _HISTORICAL_SUMMARY_PREFIXES).
_SUMMARY_PREFIXES = ("[CONTEXT COMPACTION — REFERENCE ONLY]", "[CONTEXT SUMMARY]:")
_SUMMARY_PREAMBLE_END = "avoid repeating it:"
_SUMMARY_END_MARKER = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
_MERGED_PRIOR_CONTEXT_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
_MERGED_SUMMARY_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
# How a user row that carries a handoff starts: the summary first (the
# user's message after its end marker), or the row's own text first, the
# summary after it.
_USER_CARRIER_HEADS = (*_SUMMARY_PREFIXES, _MERGED_PRIOR_CONTEXT_HEADER)
# Sections of the summary written for the model, not for a reader
# (agent/compaction_display.py _MODEL_ONLY_SECTIONS), and its ranking line.
_MODEL_ONLY_SECTIONS = ("## User Messages (verbatim, newest first)", "## Context Recovery")
_HISTORICAL_ONLY_LINE = "Historical only; newer protected-tail messages after this summary win."
# The user turn compaction adds when no human one was left
# (context_compressor.COMPRESSION_CONTINUATION_USER_CONTENT and its older wording).
_COMPRESSION_CONTINUATIONS = (
    "Continue from the compressed conversation context above. "
    "This marker exists because no human user turn was available.",
    "Continue from the compressed conversation context above. This marker exists because the compacted "
    "transcript contained no preserved user turn.",
)
# A Discord turn's routing note, which gateways stored as part of the user's
# message before they peeled it off (tui_gateway/session_history.py).
_DISCORD_TRIGGERING_NOTE_RE = re.compile(
    r"(^|\n)\[Triggering message id: `[^`\n]*` — use as `message_id` for reply/react/pin via the discord tools\.\]\n*"
)
# An image a gateway attached, and the stand-in for it in a flattened row
# (tui_gateway/session_history._IMAGE_HINT_RE, _SCREENSHOT_PLACEHOLDER).
_IMAGE_HINT = "[Image attached at: "
_IMAGE_HINT_RE = re.compile(r"\[Image attached at: [^\n\]]+\]")
_SCREENSHOT_PLACEHOLDERS_RE = re.compile(r"(?:[ \t]*\n?[ \t]*\[screenshot\])+\s*\Z")
# The sender's name a shared messaging chat's gateway puts in front of a
# message (one line, at the start).
_SENDER_TAG_RE = re.compile(r"\[([^\]\n]{1,200})\] ")
# A mid-turn /steer, stored as its own user row (agent/prompt_builder.py).
_STEER_OPEN = "[OUT-OF-BAND USER MESSAGE"
_STEER_CLOSE = "[/OUT-OF-BAND USER MESSAGE]"
# Rows Hermes shows as a one-line event, not a message
# (hermes_cli/cli_agent_setup_mixin._RESUME_EVENT_KEYS, gateway/response_filters.py).
_EVENT_LABELS = {
    "model_switch": "Model changed",
    "async_delegation_complete": "Background delegation completed",
    "process_complete": "Background process finished",
    "auto_continue": "Resumed an interrupted turn",
    "internal_notification": "Background notification",
}
# These name what finished in display_metadata.display_text.
_EVENT_NAMED_BY_METADATA = {"async_delegation_complete", "process_complete", "internal_notification"}
# The crash-recovery note of a turn resumed after Hermes was cut off,
# stored untyped before rows were typed (tui_gateway/session_history.py
# _AUTO_CONTINUE_NOTE_PREFIX): an auto_continue event too.
_AUTO_CONTINUE_NOTE_PREFIX = "[System note: Your previous turn was interrupted mid-run"


# A user-role row Hermes wrote for the model, not the user: a finished
# background process's command and output, a delegation's result
# (hermes_state_timeline._SYNTHETIC_PROMPT), and its other "[IMPORTANT: …]"
# notes. Older sessions store these untyped, so they show as a user bubble.
_HERMES_NOTICE_RE = re.compile(
    r"\s*(?:\[IMPORTANT: |\[ASYNC (?:DELEGATION )?(?:BATCH )?COMPLETE\b"
    r"|A background fan-out of \d+ subagent\(s\) you dispatched earlier has finished\."
    r"|A background subagent you dispatched earlier has finished\.)",
    re.IGNORECASE,
)


def _is_hermes_notice(text: str) -> bool:
    """Whether a user-role row's text is a notice Hermes wrote
    (_HERMES_NOTICE_RE), also behind a messaging chat's sender tag."""
    return bool(_HERMES_NOTICE_RE.match(text) or _HERMES_NOTICE_RE.match(message_sender(text)[1]))


def _is_internal_user_text(text: str) -> bool:
    """A user-role row Hermes wrote, not the user: a gateway notice
    ("[System: …]", tui_gateway _is_display_hidden_marker) or compaction's
    stand-in for a missing user turn."""
    stripped = text.strip()
    return stripped.startswith("[System:") or stripped in _COMPRESSION_CONTINUATIONS


def user_visible_text(text: str) -> str:
    """What the user wrote, for history bubbles and titles: without the
    dashboard's own wrappers (visible_chat_text) or the Discord routing note
    Hermes stored with it, and an attached image as "[image]"."""
    return _image_placeholders(_DISCORD_TRIGGERING_NOTE_RE.sub(r"\1", visible_chat_text(text)))


def _image_placeholders(text: str) -> str:
    """An image a gateway attached to the message stays a note of its path
    on the server (`[Image attached at: …/img_….png]`, then a `[screenshot]`
    stand-in per image): shown as "[image]", Hermes's own text-only placeholder
    (tui_gateway/session_history._history_dict_text), and the stand-ins go."""
    if _IMAGE_HINT not in text:
        return text
    return _IMAGE_HINT_RE.sub("[image]", _SCREENSHOT_PLACEHOLDERS_RE.sub("", text))


def message_sender(text: str) -> tuple[str, str]:
    """(who sent it, the message) for a user message of a shared messaging
    chat, where Hermes's gateway puts the sender's name in front of what they
    wrote for the model ("[name] text", gateway/run_inbound.py
    _prefix_inbound_sender_context); ("", text) for any other."""
    found = _SENDER_TAG_RE.match(text)
    return (found.group(1).strip(), text[found.end():]) if found else ("", text)


def is_compaction_summary(row: dict) -> bool:
    """A compaction handoff: flagged by Hermes (_compressed_summary), or
    recognised by its wording, which some round trips keep without the flag
    (context_compressor.is_compaction_summary_message)."""
    if row.get("is_summary"):
        return True
    if row.get("role") not in {"user", "assistant"}:
        return False
    text = str(row.get("content") or "").lstrip()
    if _MERGED_SUMMARY_DELIMITER in text:
        text = text.split(_MERGED_SUMMARY_DELIMITER, 1)[1].lstrip()
    return text.startswith(_SUMMARY_PREFIXES)


def compaction_summary_text(content: str) -> str:
    """The summary a compaction handoff holds, as Hermes shows it to a
    reader (agent/compaction_display.compaction_summary): without its
    preamble, end marker, carried text or the sections meant for the model."""
    text = content.strip()
    if _MERGED_SUMMARY_DELIMITER in text:
        text = text.split(_MERGED_SUMMARY_DELIMITER, 1)[1].strip()
    if text.startswith(_SUMMARY_PREFIXES[0]):
        end = text.find(_SUMMARY_PREAMBLE_END)
        text = text[end + len(_SUMMARY_PREAMBLE_END):] if end >= 0 else ""
    elif text.startswith(_SUMMARY_PREFIXES[1]):
        text = text[len(_SUMMARY_PREFIXES[1]):]
    text = text.split(_SUMMARY_END_MARKER, 1)[0]
    for heading in _MODEL_ONLY_SECTIONS:
        start = text.find(heading)
        if start >= 0:
            end = text.find("\n## ", start + len(heading))
            text = text[:start] + (text[end + 1:] if end >= 0 else "")
    text = "\n".join(line for line in text.splitlines() if line.strip() != _HISTORICAL_ONLY_LINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _carried_text(content: str) -> str:
    """The row's own text that a compaction handoff was folded into
    (ContextCompressor._strip_context_summary_handoff_message): "" for a
    summary on its own."""
    if _MERGED_SUMMARY_DELIMITER in content:
        prior = content.split(_MERGED_SUMMARY_DELIMITER, 1)[0].strip()
        if prior.startswith(_MERGED_PRIOR_CONTEXT_HEADER):
            prior = prior[len(_MERGED_PRIOR_CONTEXT_HEADER):].lstrip()
        return prior
    if _SUMMARY_END_MARKER in content:
        return content.split(_SUMMARY_END_MARKER, 1)[1].strip()
    return ""


def _carrier_message_text(content: str) -> str:
    """The user's message a handoff carrier holds, exactly as Hermes keys it
    (ContextCompressor._strip_context_summary_handoff_message), "" for a
    summary on its own or a row that is no handoff."""
    if not is_compaction_summary({"role": "user", "content": content}):
        return ""
    if _MERGED_SUMMARY_DELIMITER not in content and _SUMMARY_END_MARKER in content:
        return content.split(_SUMMARY_END_MARKER, 1)[1].lstrip()  # its end as typed
    return _carried_text(content)


def _shown_assistant_text(text: str) -> str:
    return _carried_text(text) if is_compaction_summary({"role": "assistant", "content": text}) else text


def _steer_text(content: str) -> str:
    """The user's words in a mid-turn /steer row, without its marker
    (conversation_compression._extract_steer_text_from_message)."""
    start = content.find(_STEER_OPEN)
    if start < 0:
        return content.strip()
    line_end = content.find("\n", start)
    body = content[line_end + 1:] if line_end >= 0 else ""
    return body.split(_STEER_CLOSE, 1)[0].strip()


def _display_metadata(row: dict) -> dict:
    metadata = _json_value(row.get("display_metadata"), {})
    return metadata if isinstance(metadata, dict) else {}


def _shown_rows(rows: list[dict]) -> list[dict]:
    """The rows as Hermes's own transcripts show them
    (tui_gateway/session_history._history_to_messages): hidden rows and
    gateway notices left out; a compaction handoff as a marker, plus the
    row's own text it was folded into; events (a model switch, a finished
    background process) as one line; a /steer as the user's words; a vetoed
    prompt as what the user typed; no Discord routing note."""
    shown = []
    for row in rows:
        kind = row.get("display_kind") or ""
        role = row.get("role")
        content = str(row.get("content") or "")
        if kind == "hidden":
            if row.get("interrupted"):
                shown.append({"role": "stopped"})
            continue
        if not kind and role == "user" and content.lstrip().startswith(_AUTO_CONTINUE_NOTE_PREFIX):
            kind = "auto_continue"
        if kind in _EVENT_LABELS:
            named = _display_metadata(row).get("display_text") if kind in _EVENT_NAMED_BY_METADATA else None
            label = named if isinstance(named, str) and named.strip() else _EVENT_LABELS[kind]
            shown.append({"role": "event", "text": label})
            continue
        if is_compaction_summary(row):
            shown.append({"role": "compaction", "summary": compaction_summary_text(content)})
            content = _carried_text(content)
            # A carried reply's tool calls are still its turn's: a reply with
            # no text of its own was dropped with them, and its call with it.
            if not content and not (role == "assistant" and row.get("tool_calls")):
                continue
            row = {**row, "content": content}
        if role == "user":
            if _is_internal_user_text(content):
                continue
            if kind == "steer":
                shown.append({"role": "steer", "text": _steer_text(content)})
                continue
            typed = _display_metadata(row).get("withheld_prompt")
            # The files sent with the message (chat_files.py), which its text
            # named for Hermes: the bubble's chips, not part of what it says.
            attachments = [] if isinstance(typed, str) else split_user_message(chat_bubble_text(content))[1]
            content = typed if isinstance(typed, str) else user_visible_text(content)
            if _is_hermes_notice(content):
                # It quotes a command line and its output, like a tool row:
                # scrubbed like one (an `sshpass -p` password showed here).
                # What the user typed is shown as typed.
                content = redact_sensitive_text(content)
            row = {**row, "content": content}
            if attachments:
                row["attachments"] = attachments
        shown.append(row)
        if row.get("interrupted"):
            shown.append({"role": "stopped"})
    return shown



def _clip(value: object, limit: int = 900) -> str:
    text = redact_sensitive_text(value).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _json_value(value: object, fallback):
    if isinstance(value, (dict, list)):
        return value
    if not value:
        return fallback
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _code_preview(code: object, limit: int = 80) -> str:
    """Code as the live row's title shows it (Hermes' build_tool_preview): on
    one line, cut to *limit* characters with "...". (Hermes also shortens
    shell-style "a; b" to "a + 1 command", which is left out here.)"""
    preview = " ".join(redact_sensitive_text(code).split())
    return preview if len(preview) <= limit else preview[: limit - 3] + "..."


def _history_tool(call: dict) -> dict:
    function = call.get("function") or {}
    name = str(function.get("name") or call.get("name") or "tool")
    arguments = _json_value(function.get("arguments") or call.get("arguments"), {})
    if not isinstance(arguments, dict):
        arguments = {}

    title_subject = None
    if name == "terminal":
        detail = _clip(arguments.get("command"), 500)
    elif name == "execute_code":
        detail = _clip(arguments.get("code"), 500)
        title_subject = _code_preview(arguments.get("code"))
    elif name in {"read_file", "write_file", "patch"}:
        detail = _clip(arguments.get("path") or arguments.get("file_path"), 500)
    elif name in {"search_files", "web_search"}:
        detail = _clip(arguments.get("pattern") or arguments.get("query"), 500)
        path = arguments.get("path")
        if path:
            detail += f" in {_clip(path, 200)}"
    else:
        safe_parts = []
        for key in ("path", "name", "action", "query", "url", "ref"):
            if arguments.get(key):
                safe_parts.append(f"{key}={_clip(arguments[key], 180)}")
        detail = " · ".join(safe_parts)

    if not title_subject:
        title_subject = detail.splitlines()[0] if detail else name
    kind = {
        "terminal": "execute", "execute_code": "execute", "read_file": "read",
        "search_files": "search", "browser_navigate": "fetch",
        "browser_click": "execute", "write_file": "edit", "patch": "edit",
    }.get(name, "other")
    return {
        "id": str(call.get("id") or ""),
        "name": name,
        "title": f"{name}: {_clip(title_subject, 220)}",
        "kind": kind,
        "status": "in_progress",
        "detail": detail,
        "elapsed_ms": None,
    }


# A tool call cut off by a stop: Hermes abandoned it
# (agent/tool_executor.py), or its command was interrupted (exit 130,
# tools/environments/base.py).
_CANCELLED_TOOL_TEXT = "[Tool execution cancelled"
_INTERRUPTED_EXIT_CODE = 130


def _history_result(tool: dict, content: object) -> tuple[str, str]:
    result = _json_value(content, None)
    status = "completed"
    detail = "Completed"
    if isinstance(result, dict):
        exit_code = result.get("exit_code")
        result_status = str(result.get("status") or "").lower()
        if result_status in {"cancelled", "interrupted"} or exit_code == _INTERRUPTED_EXIT_CODE:
            status = "cancelled"
            detail = "Cancelled"
        elif result.get("success") is False or result.get("error") or (
            isinstance(exit_code, int) and exit_code != 0
        ) or result_status in {"failed", "error", "denied"}:
            status = "failed"
            detail = "Failed"
        # A command's result reads as on the live turn's timeline.
        command_detail = (
            execute_code_result_detail(result) if tool.get("name") == "execute_code"
            else tool_result_detail(result)
        )
        if command_detail is not None:
            detail = command_detail
        elif "total_count" in result:
            count = result.get("total_count") or 0
            detail = f"{count} match" + ("" if count == 1 else "es")
        elif "content" in result and tool.get("name") == "read_file":
            line_count = len(str(result.get("content") or "").splitlines())
            detail = f"Read {line_count} line" + ("" if line_count == 1 else "s")
        elif result.get("screenshot_path"):
            detail = f"Screenshot: {_clip(result['screenshot_path'], 500)}"
        elif result.get("url"):
            detail = _clip(result["url"], 500)
    elif content:
        detail = _clip(result if isinstance(result, str) else content)
        if str(content).lstrip().startswith(_CANCELLED_TOOL_TEXT):
            status = "cancelled"
    return status, detail


def _row_tools(row: dict) -> list[dict]:
    calls = _json_value(row.get("tool_calls"), [])
    if not isinstance(calls, list):
        return []
    return [_history_tool(call) for call in calls if isinstance(call, dict)]


# Rows that stand between turns (_shown_rows): a one-line event, and where
# Hermes compacted the conversation.
_MARKER_ROLES = frozenset({"event", "compaction"})


def _starts_part(row: dict) -> bool:
    """A user message (one of files alone too), an event or a compaction
    marker: _turns starts a part with it."""
    return _is_user_message(row) or row.get("role") in _MARKER_ROLES


def _is_user_message(row: dict) -> bool:
    return row.get("role") == "user" and bool(row.get("content") or row.get("attachments"))


def _compactions_between_turns(rows: list[dict]) -> list[dict]:
    """The rows with each compaction marker between whole turns. Hermes keeps
    the newest messages verbatim when it compacts (/compress: "55 → 12"), so
    where the summary ends can fall among one turn's tool calls; marked
    there, it split the turn into two run panels. It moves to that turn's
    start: the turns above it were summarised whole, and the model still
    reads (some of) the ones below."""
    placed: list[dict] = []
    part_start = 0
    for index, row in enumerate(rows):
        later = rows[index + 1] if index + 1 < len(rows) else None
        if row.get("role") == "compaction" and later is not None and not _starts_part(later):
            placed.insert(part_start, row)
            part_start += 1
            continue
        if _starts_part(row):
            part_start = len(placed)
        placed.append(row)
    return placed


def _turns(rows: list[dict]) -> list[tuple[dict | None, list[dict]]]:
    """Split rows into (user row, the rows after it) turns. An event or a
    compaction marker starts a part of its own, (marker, the rows after it).
    The first turn can lack its user row: the history limit may cut into it."""
    turns: list[tuple[dict | None, list[dict]]] = [(None, [])]
    for row in rows:
        role = row.get("role")
        if _is_user_message(row) or role in _MARKER_ROLES:
            turns.append((row, []))
        else:
            turns[-1][1].append(row)
    return turns


def _note(text: str) -> dict:
    return {"note": text, "note_html": render_chat_markdown(text)}


def _steer_note(text: str) -> dict:
    """A /steer on the run's timeline, worded as the live run puts it in
    (chat.js "steer"); the user's words, so any HTML in them shows as text."""
    note = "⏩ Steered: " + text
    return {"note": note, "note_html": render_hermes_markdown(note)}


def _elapsed_ms(started: object, ended: object) -> int | None:
    """How long a tool call ran, from when Hermes stored the call (before it
    ran the tool) to when it stored the result; None if unknown."""
    if not isinstance(started, (int, float)) or not isinstance(ended, (int, float)) or ended < started:
        return None
    return round((ended - started) * 1000)


def _run_summary(tools: list[dict]) -> str:
    """The run panel's summary once the run is over, as chat.js words it
    (updateToolCount): "1 complete · 1 failed · 2 total"."""
    if not tools:
        return "No tool calls"
    completed = sum(tool["status"] == "completed" for tool in tools)
    failed = sum(tool["status"] in {"failed", "cancelled", "denied"} for tool in tools)
    running = len(tools) - completed - failed
    bits = [f"{count} {label}" for count, label in
            ((completed, "complete"), (running, "running"), (failed, "failed")) if count]
    return " · ".join([*bits, f"{len(tools)} total"])


def _session_reasoning(model_config: object) -> str:
    """The reasoning effort Hermes started the session with, as a live run
    names it ("default", "off" or a level), from the reasoning_config it
    stored in sessions.model_config; "" if unknown."""
    config = _json_value(model_config, None)
    if not isinstance(config, dict) or "reasoning_config" not in config:
        return ""
    reasoning = config["reasoning_config"]
    if reasoning is None:  # no level set: Hermes' default
        return DEFAULT_EFFORT
    if not isinstance(reasoning, dict):
        return ""
    if reasoning.get("enabled", True) is False:
        return "off"
    return str(reasoning.get("effort") or "").strip().lower()


def _message_at(timestamp: object) -> str:
    """When a message was stored, as an ISO time for the page (data-at: chat.js
    shows it while /timestamps is on); "" when it has none."""
    try:
        return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _short_session_id(session_id: str) -> str:
    """A session id as the live run's SESSION shows it."""
    return session_id if len(session_id) <= 15 else session_id[:12] + "…"


def _run_items(rows: list[dict], meta: dict) -> list[dict]:
    """One turn's run panel and final response(s), as the live run shows them.

    Assistant text that no tool work followed is a final response, also when
    another reply follows it (a Discord session can store two in a row). Text
    that more work followed ("Let me check first.") is narration: it goes on
    the run timeline, in order with the tool calls.
    """
    activity = {
        "kind": "activity", "role": "activity", "tools": [], "timeline": [],
        "tool_count": 0, **meta,
    }
    pending: dict[str, dict] = {}
    called_at: dict[str, object] = {}  # tool call id -> when its call was stored
    replies: list[tuple[str, object]] = []  # the final responses and when, unless more work follows
    stopped = False

    for row in rows:
        role = row.get("role")
        content = row.get("content") or ""
        if role == "stopped":
            stopped = True
        elif role == "steer":
            # Sent while the run worked: what Hermes said before it was narration.
            activity["timeline"].extend(_note(reply) for reply, _at in replies)
            replies.clear()
            activity["timeline"].append(_steer_note(row["text"]))
        elif role == "assistant":
            tools = _row_tools(row)
            if tools:
                activity["timeline"].extend(_note(reply) for reply, _at in replies)
                replies.clear()
            if content:
                # Text closes the previous tool batch. Tools requested on this
                # same row (text + tool_calls is the common shape) stay pending
                # so their results below still pair up.
                pending.clear()
                if tools:
                    activity["timeline"].append(_note(content))
                else:
                    replies.append((content, row.get("timestamp")))
            for tool in tools:
                activity["tools"].append(tool)
                tool["index"] = len(activity["tools"])
                activity["timeline"].append(tool)
                if tool["id"]:
                    pending[tool["id"]] = tool
                    called_at[tool["id"]] = row.get("timestamp")
        elif role == "tool":
            tool_id = str(row.get("tool_call_id") or "")
            tool = pending.get(tool_id)
            if tool is not None:
                tool["status"], tool["detail"] = _history_result(tool, content)
                tool["elapsed_ms"] = _elapsed_ms(called_at.get(tool_id), row.get("timestamp"))

    activity["tool_count"] = len(activity["tools"])
    activity["summary"] = _run_summary(activity["tools"])
    if stopped:
        # Stopped (its Stop, /stop, a message that interrupted it): as the
        # live run's panel says once it is stopped, with the calls it cut off
        # cancelled (chat.js stopRun, cancelUnfinishedTools).
        activity["state"] = "stopped"
        activity["summary"] = "Stopped"
        for tool in activity["tools"]:
            if tool["status"] not in {"completed", "failed", "cancelled", "denied"}:
                tool["status"], tool["detail"] = "cancelled", tool["detail"] or "Cancelled"
    # A turn that ended on a tool call has no final response: its run panel,
    # narration included, stays open, as the live turn leaves it.
    activity["open"] = not replies
    items = [activity] if activity["timeline"] else []
    items.extend(
        {
            "kind": "assistant", "role": "assistant", "text": reply,
            "html": render_reply(reply, render_chat_markdown), "model": meta["model"], "provider": meta["provider"],
            "at": _message_at(at),
        }
        for reply, at in replies
    )
    return items


def _marker_item(row: dict) -> dict:
    if row["role"] == "event":
        return {"kind": "event", "role": "event", "text": row["text"]}
    return {
        "kind": "compaction", "role": "compaction", "summary": row["summary"],
        "summary_html": render_chat_markdown(row["summary"]) if row["summary"] else "",
    }


def build_session_messages(rows: list[dict], session_meta: dict | None = None) -> list[dict]:
    """Turn persisted user/assistant/tool rows into chat presentation items:
    per turn, the user's message, a run panel and a final response, with
    Hermes's events and compactions in between (_shown_rows)."""
    session = session_meta or {}
    # A messaging platform's chat (Discord, Telegram, ...), whose shared
    # channels name each message's sender in front of it.
    messaging = bool(session.get("source")) and not is_resumable(session.get("source")) \
        and session.get("source") not in NON_CHAT_SOURCES
    # What a live run's panel shows: the model and provider names it shows
    # (build_run_meta), not the stored ids, the reasoning effort and the session.
    meta = {
        "model": friendly_model_name(session.get("model") or ""),
        "provider": friendly_provider_name(session.get("billing_provider") or ""),
        "reasoning": _session_reasoning(session.get("model_config")),
        "session": _short_session_id(str(session.get("id") or "")),
    }
    messages: list[dict] = []
    for first_row, rows_after in _turns(_compactions_between_turns(_shown_rows(rows))):
        if first_row is not None and first_row["role"] in _MARKER_ROLES:
            messages.append(_marker_item(first_row))
        elif first_row is not None:
            sender, text = message_sender(first_row["content"]) if messaging else ("", first_row["content"])
            messages.append({
                "kind": "user", "role": "user", "text": text, "sender": sender,
                "timestamp": first_row.get("timestamp"), "at": _message_at(first_row.get("timestamp")),
                "attachments": first_row.get("attachments") or [],
            })
        messages.extend(_run_items(rows_after, meta))
    return messages


def get_session_messages(
    session_id: str, limit: int = 300, before: float | None = None
) -> list[dict]:
    """The chat's history as Hermes shows it, its newest *limit* messages:
    every session of its compression chain, the turns an in-place compaction
    archived, none of the rows it rewound. *before* (wall-clock seconds)
    leaves out the rows stored from then on, e.g. those of a turn that is
    still running."""
    lineage, rows = _read_display_rows(session_id, limit, before)
    # Every column: model_config (the reasoning effort) is missing from an
    # older state.db. The model is the live tip's; the session shown is the
    # one opened, as its live run shows it.
    session_rows = query_state_db("SELECT * FROM sessions WHERE id = ? LIMIT 1", (lineage[-1],))
    session_meta = {**(session_rows[0] if session_rows else {}), "id": session_id}
    return build_session_messages(rows, session_meta)
