"""What the dashboard reads of Hermes's state.db, for `doctor`.

Read off the queries in app/db.py and the services that query state.db
(sessions.py, chat_reads.py, activity.py, cost.py, model.py,
sessions_stats.py, tasks.py, web_chat_commands.py). Keep it in step with them:
a column a query starts to use without asking state_db_columns() first is
NEEDED; one it asks about first, and does without, is USED_IF_THERE.

tests/test_cli_doctor.py checks the v0.23 schema the tests build
(tests/hermes_state_v023.py) against these.
"""

# Read with no fallback: without one, a page fails.
NEEDED = {
    "sessions": (
        "id", "source", "model", "started_at", "ended_at", "message_count", "title", "display_name",
        "billing_provider", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
        "estimated_cost_usd", "actual_cost_usd",
    ),
    "messages": (
        "id", "session_id", "role", "content", "timestamp", "tool_call_id", "tool_calls", "tool_name",
    ),
}

# Read when there, done without on an older state.db: a missing one costs a
# feature (compression chains, hidden or archived chats, per-route cost,
# cron run names), not a page.
USED_IF_THERE = {
    "sessions": (
        "parent_session_id", "end_reason", "model_config", "session_key", "last_activity_at", "archived",
        "hidden", "created_source", "billing_mode", "billing_base_url",
    ),
    "messages": (
        "active", "compacted", "display_kind", "display_metadata", "_compressed_summary", "finish_reason",
        "message_uid", "absorbed_message_uids",
    ),
    "session_model_usage": (
        "session_id", "model", "billing_provider", "billing_mode", "billing_base_url", "task", "input_tokens",
        "output_tokens", "cache_read_tokens", "cache_write_tokens", "estimated_cost_usd", "actual_cost_usd",
        "last_seen",
    ),
    "session_admissions": ("seq", "request_id", "principal_id", "target_session_id"),
    "state_meta": ("key", "value"),
}


def missing(columns_by_table: dict[str, set[str]], wanted: dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
    """table -> its wanted columns that *columns_by_table* lacks (all of them
    for a table it lacks), for the tables that lack any."""
    gaps = {}
    for table, columns in wanted.items():
        have = columns_by_table.get(table, set())
        lacking = [column for column in columns if column not in have]
        if lacking:
            gaps[table] = lacking
    return gaps
