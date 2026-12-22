"""Read-only access to Hermes' live session store (~/.hermes/state.db).

The DB is in WAL mode and actively written by the running gateway process, so:
- connections are strictly read-only (`mode=ro` URI),
- every query retries with backoff on `database is locked`.

Timestamp note: `sessions.started_at` / `ended_at` and `messages.timestamp`
are stored as UNIX EPOCH FLOATS (verified against the live DB), so period
cutoffs are plain float comparisons — e.g.
`WHERE started_at >= :cutoff` with `cutoff = time.time() - 86400`.
"""
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from app.agent_context import path_for
from app.config import STATE_DB_PATH

RETRY_DELAYS_S = (0.05, 0.15, 0.3)
# Sessions Hermes keeps that nobody continues as a chat: its own non-chat
# sources (hermes_state_legacy_refusal._NON_CHAT_SOURCES: subagent, cron,
# batch, kanban, curator, tool), plus the finite `chat -q` / `-z` runs every
# human picker hides (hermes_state_sessions.INTERNAL_LISTING_SOURCES).
NON_CHAT_SOURCES = ("subagent", "cron", "batch", "kanban", "curator", "tool", "oneshot")

T = TypeVar("T")


class StateDbUnavailable(RuntimeError):
    """The Hermes session store doesn't exist (fresh install, wrong HOME)."""


def state_db_path():
    """state.db of the agent being read (agent_context): the live store, or
    a mirror's copy of another agent's."""
    return path_for(STATE_DB_PATH, "state.db")


def get_state_db_conn() -> sqlite3.Connection:
    path = state_db_path()
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        raise StateDbUnavailable(f"Hermes session database not found at {path}") from None
    except OSError as e:
        # There but out of reach, e.g. behind an unsearchable directory: as
        # unreadable as a file sqlite can't open, so callers that cope with
        # sqlite3.Error cope with this too.
        raise sqlite3.OperationalError(e.strerror or str(e)) from e
    # as_uri() percent-encodes the path: a raw "?" or "#" in it would cut the
    # URI short and drop mode=ro. It refuses a relative path.
    conn = sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    return conn


def query_state_db(sql: str, params: tuple = ()) -> list[dict]:
    """Run a read-only query, retrying on lock contention. Rows as plain dicts."""
    last_error: Exception | None = None
    for delay in (0, *RETRY_DELAYS_S):
        if delay:
            time.sleep(delay)
        try:
            conn = get_state_db_conn()
            try:
                return [dict(row) for row in conn.execute(sql, params).fetchall()]
            finally:
                conn.close()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower():
                raise
            last_error = e
    raise last_error


def read_state_db(read: Callable[[sqlite3.Connection], T]) -> T:
    """Run *read* on one read-only connection inside one read transaction, so
    every query it makes sees the same state.db (a compaction committing in
    between can't show half of it), retrying on lock contention."""
    last_error: Exception | None = None
    for delay in (0, *RETRY_DELAYS_S):
        if delay:
            time.sleep(delay)
        try:
            conn = get_state_db_conn()
            try:
                conn.execute("BEGIN")
                return read(conn)
            finally:
                conn.close()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower():
                raise
            last_error = e
    raise last_error


def state_db_columns(table: str) -> set[str]:
    """The table's columns; empty when an older state.db lacks the table."""
    return {row["name"] for row in query_state_db(f"PRAGMA table_info({table})")}


def json_marker_sql(column: str, path: str) -> str:
    """json_extract(*column*, *path*) that is NULL, not an error, for text
    that isn't JSON: json_extract raises on it, hence json_valid first, as
    Hermes does (hermes_state_common._sql_json_extract)."""
    return f"json_extract(CASE WHEN json_valid({column}) THEN {column} ELSE json_object() END, '{path}')"


def delegated_session_sql(alias: str = "sessions") -> str:
    """A WHERE condition true for a subagent's session, or "0" for an older
    state.db without sessions.model_config. A subagent started under a
    gateway chat or a cron run keeps its parent's source ("desktop", "cron"),
    so Hermes tells it by the _delegate_from marker it stores in model_config
    (hermes_state_common.py)."""
    if "model_config" not in state_db_columns("sessions"):
        return "0"
    return f"{json_marker_sql(f'{alias}.model_config', '$._delegate_from')} IS NOT NULL"


def shown_messages_sql(alias: str = "messages") -> str:
    """A WHERE condition for the rows Hermes's own transcripts show (its
    display set, hermes_state_messages._DISPLAY_ACTIVE_CLAUSE and
    DISPLAY_VISIBLE_SQL): the live rows and the ones in-place compaction
    archived (active = 0, compacted = 1), never a rewound one (/undo, or the
    superseded original of a carried tail: active = 0, compacted = 0), and no
    hidden or model-only row. Copies of one message still need folding
    (sessions.display_rows). "1" for a state.db without those columns."""
    columns = state_db_columns("messages")
    clauses = []
    if "active" in columns:
        clauses.append(
            f"({alias}.active = 1 OR {alias}.compacted = 1)" if "compacted" in columns else f"{alias}.active = 1"
        )
    if "display_kind" in columns:
        clauses.append(f"COALESCE({alias}.display_kind, '') <> 'hidden'")
    if "display_metadata" in columns:
        clauses.append(f"COALESCE({json_marker_sql(f'{alias}.display_metadata', '$.model_only')}, 0) = 0")
    return " AND ".join(clauses) or "1"


def live_messages_sql(alias: str = "messages") -> str:
    """A WHERE condition for the rows of a session's live transcript (what
    the model reads next turn): active = 1, or "1" for an older state.db."""
    return f"{alias}.active = 1" if "active" in state_db_columns("messages") else "1"


def visible_sessions_sql(alias: str = "sessions") -> str:
    """A WHERE condition that leaves out the sessions Hermes hides
    (sessions.hidden), or "1" for an older state.db without that column."""
    if "hidden" not in state_db_columns("sessions"):
        return "1"
    return f"COALESCE({alias}.hidden, 0) = 0"
