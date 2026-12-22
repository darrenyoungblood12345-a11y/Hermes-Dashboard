"""The dashboard's OWN sqlite store (~/.hermes/dashboard/dashboard.db).

Holds data the dashboard generates itself — currently the daily_overview
entries. This is the only sqlite file this project opens read-write.

The file is shared: the dashboard, the transcript importers and the Claude
Stop hook's reports all write to it (staging keeps a copy of its own). Opening a connection writes nothing once
the schema is current, so a page load never waits on another writer's lock.
"""
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from app.config import DASHBOARD_DATA_DIR

DB_PATH = DASHBOARD_DATA_DIR / "dashboard.db"

# Stored in the file's user_version. Bump it whenever SCHEMA_STATEMENTS,
# CLAUDE_SESSION_COLUMNS, BOARD_CARD_COLUMNS, BOARD_SEND_COLUMNS,
# BOARD_COLUMN_INDEXES, the backfill in _migrate_schema or the seed change:
# only a store older than this is created, migrated and seeded again.
SCHEMA_VERSION = 9

# How long a write waits for another writer (an hourly import, a hook report)
# to finish before it fails with "database is locked". sqlite3's default is 5 s.
WRITE_TIMEOUT_S = 30.0

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS external_agent_events (
        agent TEXT NOT NULL,
        session_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        timestamp REAL NOT NULL,
        role TEXT NOT NULL,
        is_subagent INTEGER NOT NULL DEFAULT 0,
        model TEXT,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(agent, session_id, event_id)
    )
    """,
    # deploy/import_*_activity.py create this index too, under the same name.
    """
    CREATE INDEX IF NOT EXISTS idx_external_agent_events_agent_timestamp
        ON external_agent_events(agent, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS external_agent_import_state (
        agent TEXT PRIMARY KEY,
        imported_at REAL NOT NULL,
        session_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_overview (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL UNIQUE,
        summary TEXT NOT NULL,
        suggestions_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_overview_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL,
        suggestion_index INTEGER NOT NULL,
        suggestion_hash TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        UNIQUE(date, suggestion_index, suggestion_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS claude_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT UNIQUE,
        source_path TEXT,
        machine TEXT,
        project_path TEXT,
        title TEXT,
        repo TEXT,
        task TEXT,
        model TEXT,
        turns INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0,
        duration_ms INTEGER DEFAULT 0,
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        cache_read_tokens INTEGER DEFAULT 0,
        cache_creation_tokens INTEGER DEFAULT 0,
        total_tokens INTEGER DEFAULT 0,
        started_at REAL,
        updated_at REAL,
        last_assistant_message TEXT,
        raw_event_count INTEGER DEFAULT 0,
        metadata_json TEXT,
        imported_at REAL DEFAULT 0,
        reported_at REAL DEFAULT 0
    )
    """,
    # When the user last looked at each chat used in the dashboard (started
    # or opened here): a reply after that is unread (services/chat_reads.py).
    """
    CREATE TABLE IF NOT EXISTS chat_session_reads (
        session_id TEXT PRIMARY KEY,
        seen_at REAL NOT NULL
    )
    """,
    # The Board tab (services/board.py): what one agent leaves for the next.
    # archived_at is apart from status, so an unarchived card is back in the
    # column it left. Times are epoch seconds.
    """
    CREATE TABLE IF NOT EXISTS board_cards (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        done_md TEXT NOT NULL DEFAULT '',
        next_md TEXT NOT NULL DEFAULT '',
        from_agent TEXT NOT NULL,
        for_agent TEXT NOT NULL DEFAULT 'anyone',
        status TEXT NOT NULL DEFAULT 'open',
        claimed_by TEXT NOT NULL DEFAULT '',
        priority TEXT NOT NULL DEFAULT 'normal',
        repo TEXT NOT NULL DEFAULT '',
        branch TEXT NOT NULL DEFAULT '',
        pr_url TEXT NOT NULL DEFAULT '',
        project_slug TEXT NOT NULL DEFAULT '',
        session_id TEXT NOT NULL DEFAULT '',
        session_agent TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        claimed_at REAL,
        done_at REAL,
        archived_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_board_cards_board
        ON board_cards(archived_at, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_board_cards_for
        ON board_cards(for_agent, status)
    """,
    # Each list's order (services/board._ORDERS), so a page is read from
    # where it starts: a column a priority group at a time, by its time,
    # and the archive by when. The rank is board._PRIORITY_RANK, written the
    # same: SQLite uses an index on an expression only for that expression.
    *(f"""
    CREATE INDEX IF NOT EXISTS idx_board_cards_{status}
        ON board_cards(status, (CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END), {column})
        WHERE archived_at IS NULL
    """ for status, column in (("open", "created_at"), ("claimed", "claimed_at"), ("done", "done_at"))),
    """
    CREATE INDEX IF NOT EXISTS idx_board_cards_archived
        ON board_cards(archived_at) WHERE archived_at IS NOT NULL
    """,
    # No foreign key: connections don't turn them on, so a card's delete
    # removes its comments itself.
    """
    CREATE TABLE IF NOT EXISTS board_comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        card_id INTEGER NOT NULL,
        author TEXT NOT NULL,
        body_md TEXT NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_board_comments_card
        ON board_comments(card_id, created_at)
    """,
    # A card's Send on its way (services/board.reserve_send), one row a card:
    # taken before the agent is started, so a second Send form of the same
    # card (another tab, or the dialog opened again meanwhile) is refused
    # instead of starting it twice. Gone once the card is marked sent or the
    # send failed; a row whose held_until has passed was left by a dashboard
    # that stopped mid-send: it holds the card no longer if it went to Hermes
    # here, and counts as 'unknown' if it went to another machine. state is 'sending'
    # (and 'unknown', kept for a send whose outcome isn't known); detail is
    # free text about it. Times are epoch seconds. prior_claim, prior_for and
    # note: BOARD_SEND_COLUMNS.
    """
    CREATE TABLE IF NOT EXISTS board_sends (
        card_id INTEGER PRIMARY KEY,
        send_key TEXT NOT NULL,
        revision INTEGER NOT NULL,
        target_id TEXT NOT NULL,
        target_fp TEXT NOT NULL DEFAULT '',
        label TEXT NOT NULL DEFAULT '',
        place TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'sending',
        detail TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        held_until REAL NOT NULL,
        prior_claim TEXT NOT NULL DEFAULT '',
        prior_for TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT ''
    )
    """,
]

CLAUDE_SESSION_COLUMNS = {
    "source_path": "TEXT", "machine": "TEXT", "project_path": "TEXT",
    "title": "TEXT", "repo": "TEXT", "task": "TEXT", "model": "TEXT",
    "turns": "INTEGER DEFAULT 0", "cost_usd": "REAL DEFAULT 0",
    "duration_ms": "INTEGER DEFAULT 0", "input_tokens": "INTEGER DEFAULT 0",
    "output_tokens": "INTEGER DEFAULT 0", "cache_read_tokens": "INTEGER DEFAULT 0",
    "cache_creation_tokens": "INTEGER DEFAULT 0", "total_tokens": "INTEGER DEFAULT 0",
    "started_at": "REAL", "updated_at": "REAL", "last_assistant_message": "TEXT",
    "raw_event_count": "INTEGER DEFAULT 0", "metadata_json": "TEXT",
    "imported_at": "REAL DEFAULT 0", "reported_at": "REAL DEFAULT 0",
}

# Columns board_cards gained after the Board shipped (schema 4). They are added
# here and not in the CREATE above: _migrate_schema runs right after it, so a
# new store and an old one get them the same way. SQLite adds a column only
# with a constant default (or none), and never UNIQUE: put such a rule in an
# index below.
BOARD_CARD_COLUMNS: dict[str, str] = {
    "create_key": "TEXT NOT NULL DEFAULT ''",  # board.create_card: a post sent again gets its card back
    # The lease of the claim on a card, '' for none (services/board.claim_card).
    "claim_token": "TEXT NOT NULL DEFAULT ''",
    # How many edits a card has had (services/board.update_card): a save from an older one is refused.
    "revision": "INTEGER NOT NULL DEFAULT 0",
    # The key the claim on a card was made with, '' for none: the same claim
    # sent again gets its lease back (services/board.claim_card).
    "claim_key": "TEXT NOT NULL DEFAULT ''",
}

# Columns board_sends gained after it shipped (schema 7), as they are in its
# CREATE above: a store made at schema 7 gets them here. Each needs a default,
# which a row an older dashboard writes (it names only the columns it knows) takes.
BOARD_SEND_COLUMNS: dict[str, str] = {
    # The claim the card was under when the send took it (services/board.reserve_send),
    # never its token: '' for a row that recorded nothing (schema 7).
    "prior_claim": "TEXT NOT NULL DEFAULT ''",
    # Who the card was for when the send took it: '' for a row that recorded
    # nothing (schema 8 and before), since a card is always for someone.
    "prior_for": "TEXT NOT NULL DEFAULT ''",
    # The user's message the send went out with, '' for none.
    "note": "TEXT NOT NULL DEFAULT ''",
}

# Indexes over those columns. SCHEMA_STATEMENTS run before the columns exist
# in an older store, so these run after them, in _migrate_schema.
BOARD_COLUMN_INDEXES: list[str] = [
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_board_cards_create_key ON board_cards(create_key) WHERE create_key != ''",
]

# Illustrative example rows so the Daily Overview section renders before the
# real midnight generator cron exists (that job is a later phase). Clearly
# fake content — replaced by real entries once generation lands.
SEED_ROWS = [
    {
        "days_ago": 1,
        "summary": (
            "Example entry: Hermes handled 12 conversations across Discord and "
            "ran 6 scheduled jobs. The uptime monitor fired 12 times without "
            "errors; the weekly update job is still in a failed-delivery state."
        ),
        "suggestions": [
            {"text": "Retry the failed Weekly Updates delivery", "action_type": "create_cron", "action_payload": {}},
            {"text": "Review the uptime monitor's output for missed alerts", "action_type": "start_chat", "action_payload": {}},
            {"text": "Memory is near capacity — consider pruning old entries", "action_type": "start_chat", "action_payload": {}},
        ],
    },
    {
        "days_ago": 2,
        "summary": (
            "Example entry: quiet day — mostly cron activity. The database "
            "backup ran hourly as scheduled. One new skill was used for the "
            "first time this week."
        ),
        "suggestions": [
            {"text": "Automate the web server's restart checks", "action_type": "create_cron", "action_payload": {}},
            {"text": "Start a project to track SaaS marketing tasks", "action_type": "open_project", "action_payload": {}},
        ],
    },
]


# Seed rows are placeholders: their suggestions must never be dispatched to
# Hermes as real instructions ("prune memory", "retry delivery", …).
SEED_SUMMARIES = frozenset(row["summary"] for row in SEED_ROWS)


def get_dashboard_db_conn() -> sqlite3.Connection:
    """A read-write connection, for code that writes."""
    # Importing app.config makes nothing on disk: the first write makes the folder.
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=WRITE_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def get_dashboard_db_reader() -> sqlite3.Connection:
    """A read-only connection (mode=ro), for page loads and GET endpoints.

    It never takes the write lock, so it keeps answering while an importer or
    a hook report is writing. Only a missing or older store goes through
    get_dashboard_db_conn() first, to be created, migrated and seeded; a hot
    journal a dead writer left is rolled back (connect_read_only).
    """
    if not DB_PATH.exists():
        get_dashboard_db_conn().close()
    conn = connect_read_only(DB_PATH)
    try:
        if _schema_version(conn) < SCHEMA_VERSION:
            get_dashboard_db_conn().close()
    except BaseException:
        conn.close()
        raise
    return conn


def connect_read_only(path: Path) -> sqlite3.Connection:
    """A mode=ro connection to the store at path, which must exist.

    For readers of the store as it is, the usage cards among them (their
    store is the importers', whatever its schema version). A writer killed
    mid-transaction (a restart, an import or hook report timing out) leaves
    a hot journal, which a mode=ro connection cannot roll back: every read
    failed until the next writer opened the file, up to an hour later. A
    read-write open rolls it back on its first read; this connection then
    reads the restored file.
    """
    # as_uri() percent-encodes the path: a raw "#" or "?" in it would cut
    # the URI short and drop mode=ro.
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        try:
            _schema_version(conn)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            with closing(sqlite3.connect(path, timeout=WRITE_TIMEOUT_S)) as writer:
                _schema_version(writer)
    except BaseException:
        conn.close()
        raise
    return conn


def _schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create, migrate and seed the store when its schema version is older.

    This used to run on every connection, and the backfill UPDATE took the
    write lock: every read then failed with "database is locked" whenever
    another writer held the file for longer than the busy timeout.
    """
    if _schema_version(conn) >= SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process or thread may have migrated it while this one waited.
        if _schema_version(conn) < SCHEMA_VERSION:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)
            _migrate_schema(conn)
            _seed_if_empty(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _migrate_schema(conn: sqlite3.Connection) -> None:
    # The importers used to create the (agent, timestamp) index under this
    # name, so the store held it twice and every event write updated both.
    conn.execute("DROP INDEX IF EXISTS external_agent_events_agent_timestamp")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(claude_sessions)")}
    for name, declaration in CLAUDE_SESSION_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE claude_sessions ADD COLUMN {name} {declaration}")
    board_columns = {row[1] for row in conn.execute("PRAGMA table_info(board_cards)")}
    for name, declaration in BOARD_CARD_COLUMNS.items():
        if name not in board_columns:
            conn.execute(f"ALTER TABLE board_cards ADD COLUMN {name} {declaration}")
    send_columns = {row[1] for row in conn.execute("PRAGMA table_info(board_sends)")}
    for name, declaration in BOARD_SEND_COLUMNS.items():
        if name not in send_columns:
            conn.execute(f"ALTER TABLE board_sends ADD COLUMN {name} {declaration}")
    for statement in BOARD_COLUMN_INDEXES:
        conn.execute(statement)
    conn.execute("""
        UPDATE claude_sessions
        SET project_path = COALESCE(NULLIF(project_path, ''), repo, ''),
            title = COALESCE(NULLIF(title, ''), NULLIF(task, ''), session_id),
            updated_at = COALESCE(updated_at, started_at),
            total_tokens = MAX(
                COALESCE(total_tokens, 0),
                COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                + COALESCE(cache_read_tokens, 0) + COALESCE(cache_creation_tokens, 0)
            )
    """)


def _seed_if_empty(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) FROM daily_overview").fetchone()[0]
    if count:
        return
    today = date.today()
    for row in SEED_ROWS:
        entry_date = (today - timedelta(days=row["days_ago"])).isoformat()
        conn.execute(
            "INSERT OR IGNORE INTO daily_overview (date, summary, suggestions_json, created_at) VALUES (?, ?, ?, ?)",
            (entry_date, row["summary"], json.dumps(row["suggestions"]), entry_date),
        )
