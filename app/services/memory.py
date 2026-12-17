"""Memory store display: char usage gauges + entry previews.

Content lives in ~/.hermes/memories/MEMORY.md and USER.md. Entries are
separated by lines containing just `§` (verified against the live files —
no markdown headings are used). View-only: never writes, respects .lock
files defensively.
"""
import time

from app.agent_context import path_for
from app.colors import pct_color
from app.config import MEMORIES_DIR, get_memory_limits
from app.markdown import markdown_to_text, render_memory_markdown

STORE_FILES = {"memory": "MEMORY.md", "user": "USER.md"}
STORE_LABELS = {"memory": "Agent Memory", "user": "User Profile"}
ENTRY_DELIMITER = "§"
PREVIEW_CHARS = 80


def _read_store(store: str) -> str:
    path = path_for(MEMORIES_DIR, "memories") / STORE_FILES[store]
    if not path.exists():
        return ""
    lock = path.with_suffix(path.suffix + ".lock")
    # If a write is actively in flight (fresh lock), wait briefly once.
    if lock.exists() and time.time() - lock.stat().st_mtime < 2:
        time.sleep(0.2)
    try:
        return path.read_text()
    except Exception:
        return ""


def _split_entries(content: str) -> list[str]:
    entries = [
        block.strip()
        for block in content.split(f"\n{ENTRY_DELIMITER}\n")
        if block.strip() and block.strip() != ENTRY_DELIMITER
    ]
    return entries


def _preview(block: str) -> str:
    # Cut the plain text, not the Markdown: the full view renders the entry,
    # and a cut through raw `code` left a dangling backtick in the preview.
    text = markdown_to_text(block)
    return text[:PREVIEW_CHARS] + ("…" if len(text) > PREVIEW_CHARS else "")


def _usage(store: str, limit: int) -> dict:
    chars = len(_read_store(store))
    return {"label": STORE_LABELS[store], "chars": chars, "limit": limit, "color": pct_color(chars, limit)}


def get_memory_summary() -> dict:
    """Usage per store. Hermes refuses a write once that store is full, so a
    combined total read green while Agent Memory alone was 71% full."""
    memory_limit, user_limit = get_memory_limits()
    return {"memory": _usage("memory", memory_limit), "user": _usage("user", user_limit)}


def get_recent_entries(n: int = 8) -> list[dict]:
    # Files carry no per-entry timestamps; "recent" = last entries by file
    # position (Hermes appends new facts at the bottom). Take them from each
    # store in turn: slicing the concatenation meant 8+ USER.md entries hid
    # every agent-memory entry, however new.
    newest_first = {
        store: list(reversed(_split_entries(_read_store(store)))) for store in STORE_FILES
    }
    recent = []
    while len(recent) < n and any(newest_first.values()):
        for store, blocks in newest_first.items():
            if blocks and len(recent) < n:
                recent.append({"store": store, "block": blocks.pop(0)})
    return [
        {
            "store": e["store"],
            "store_label": STORE_LABELS[e["store"]],
            "preview": _preview(e["block"]),
        }
        for e in recent
    ]


def get_full_content(store: str) -> dict:
    if store not in STORE_FILES:
        store = "memory"
    content = _read_store(store)
    memory_limit, user_limit = get_memory_limits()
    limit = memory_limit if store == "memory" else user_limit
    # § separators render poorly as markdown; show entries as separate blocks.
    as_markdown = "\n\n---\n\n".join(_split_entries(content))
    return {
        "store": store,
        "store_label": STORE_LABELS[store],
        "chars": len(content),
        "limit": limit,
        "color": pct_color(len(content), limit),
        "rendered_html": render_memory_markdown(as_markdown),
    }
