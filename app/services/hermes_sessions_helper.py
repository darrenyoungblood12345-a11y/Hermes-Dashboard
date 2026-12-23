"""Hermes's own chat-session list, served to the dashboard (hermes_sessions.py).

Runs under Hermes's interpreter, never the dashboard's, and imports Hermes's
own listing: the one `hermes sessions browse` and the CLI's /resume show,
which keeps compression chains to their newest segment, leaves out branch,
delegate and hidden sessions and earlier reset segments, and labels
gateway-owned chats by the surface that made them. Nothing here writes: the
store is opened for reading only, as Hermes's ACP catalog reads it.

Protocol: argv is (hermes-agent dir, state.db path). One "ready" line once
Hermes is imported, then one JSON reply line per JSON request line on stdin:
{"limit": N} -> {"rows": [...]} or {"error": "..."}.
"""
import json
import sys
from pathlib import Path

ROW_FIELDS = (
    "id", "source", "created_source", "title", "display_name", "preview",
    "message_count", "last_active", "started_at",
)
# Sessions that aren't chats: the dashboard's db.NON_CHAT_SOURCES (Hermes's
# own non-chat sources, and one-shot runs its pickers hide). A copy: this
# runs under Hermes's interpreter, which can't import the dashboard.
EXCLUDED_SOURCES = ["subagent", "cron", "batch", "kanban", "curator", "tool", "oneshot"]


def main() -> None:
    hermes_dir, db_path = sys.argv[1], Path(sys.argv[2])
    # Hermes may print while it loads or lists; only replies go to stdout.
    replies, sys.stdout = sys.stdout, sys.stderr
    sys.path.insert(0, hermes_dir)
    from hermes_cli.gateway_session_store import SurfaceLabelReader

    try:
        # A reader never creates, migrates or repairs the store.
        from persistence_assembly import open_persistence_reader as open_store
    except ImportError:
        # Hermes before its storage interface, whose listing read a SessionDB.
        # After it, that listing refuses one: every list failed and was the
        # dashboard's own.
        from hermes_state import SessionDB

        def open_store(path: Path) -> SessionDB:
            return SessionDB(db_path=path, read_only=True)

    def reply(payload: dict) -> None:
        replies.write(json.dumps(payload, default=str) + "\n")
        replies.flush()

    reply({"ready": True})
    for line in sys.stdin:
        try:
            request = json.loads(line)
            with open_store(db_path) as store:
                rows = SurfaceLabelReader(store).list_sessions_rich(
                    exclude_sources=EXCLUDED_SOURCES,
                    limit=int(request.get("limit") or 30),
                    order_by_last_active=True,
                    compact_rows=True,
                    # An empty session is no chat to open (ACP's own catalog
                    # leaves it out too), and the dashboard's query never lists one.
                    min_message_count=1,
                )
            reply({"rows": [{field: row.get(field) for field in ROW_FIELDS} for row in rows]})
        except Exception as exc:  # one bad request must not end the helper
            reply({"error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
