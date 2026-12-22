"""Daily overview entries from the dashboard's own store."""

from app.dashboard_db import get_dashboard_db_reader
from app.services.chat import live_handoffs
from app.services.daily_actions import (
    handoff_token,
    is_example_summary,
    parse_suggestions,
    suggestion_fingerprint,
)


def get_daily_overview(limit: int = 31) -> list[dict]:
    conn = get_dashboard_db_reader()
    try:
        rows = conn.execute(
            "SELECT date, summary, suggestions_json FROM daily_overview ORDER BY date DESC LIMIT ?",
            (limit,),
        ).fetchall()
        done_rows = conn.execute(
            "SELECT date, suggestion_index, suggestion_hash FROM daily_overview_actions"
        ).fetchall()
    finally:
        conn.close()

    done_keys = {
        (row["date"], row["suggestion_index"], row["suggestion_hash"])
        for row in done_rows
    }
    running = live_handoffs()
    entries = []
    for row in rows:
        suggestions = []
        for index, suggestion in enumerate(parse_suggestions(row["suggestions_json"])):
            fingerprint = suggestion_fingerprint(suggestion)
            done = (row["date"], index, fingerprint) in done_keys
            # Its "Do it" chat turn is still running or queued.
            in_progress = not done and handoff_token(row["date"], index, suggestion) in running
            suggestions.append({
                **suggestion,
                # Names the suggestion its "Do it" was shown beside (daily_dispatch).
                "fingerprint": fingerprint,
                "enabled": not (done or in_progress),
                "done": done,
                "in_progress": in_progress,
            })
        entries.append({
            "date": row["date"],
            "summary": row["summary"] or "",
            "suggestions": suggestions,
            "is_example": is_example_summary(row["summary"]),
        })
    return entries
