"""Stats bar: totals + humanized last-active."""
import time

from app.cache import ttl_cache
from app.db import query_state_db, visible_sessions_sql


def humanize_ago(epoch: float) -> str:
    delta = max(0, time.time() - epoch)
    if delta < 60:
        return "just now"
    if delta < 3600:
        minutes = int(delta // 60)
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    if delta < 86400:
        hours = int(delta // 3600)
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = int(delta // 86400)
    return f"{days} day{'s' if days != 1 else ''} ago"


@ttl_cache(15)
def get_stats() -> dict:
    """Totals for the Hermes page's stats bar. The sessions Hermes hides
    don't count, and neither do their messages.

    Messages is the one count the Cost card's All period shows too, and
    Hermes's own: the sum of the sessions' message_count, the length of each
    session's current transcript, which `/usage` shows for a session and
    `hermes insights` sums beside its tokens and cost
    (agent/insights.py _compute_overview), over the same sessions as the
    card's tokens and cost. So compaction and /undo lower it: it is not every
    message ever sent, and the stat says so (partials/stats.html). Every row
    of `messages` (`hermes sessions stats`) counts each compaction's archived
    copies and the rows /undo removed as well (46,661 against 41,668 on one
    install for the same 1,151 sessions), and matches no other number on the page."""
    shown = visible_sessions_sql()
    shown_messages = f"messages WHERE session_id NOT IN (SELECT id FROM sessions WHERE NOT ({shown}))"
    totals = query_state_db(
        "SELECT COALESCE(SUM(message_count), 0) AS total_messages, COUNT(*) AS total_sessions"
        f" FROM sessions WHERE {shown}"
    )[0]
    last_active = query_state_db(
        f"""
        SELECT MAX(ts) AS ts FROM (
            SELECT MAX(started_at) AS ts FROM sessions WHERE {shown}
            UNION ALL
            SELECT MAX(timestamp) AS ts FROM {shown_messages}
        )
        """
    )[0]["ts"]
    return {
        "total_messages": totals["total_messages"],
        "total_sessions": totals["total_sessions"],
        "last_active_human": humanize_ago(last_active) if last_active else "never",
    }
