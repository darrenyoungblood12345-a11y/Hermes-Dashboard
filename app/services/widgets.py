"""Per-project widgets/tools, stored as a `widgets:` list in the frontmatter
of ~/.hermes/projects/<slug>.md (see projects.py for the file convention).

    widgets:
    - id: a1b2c3d4
      type: note            # note | link | crypto_chart | mining_calc
      title: Launch notes
      config: { text: "..." }

Parsing must never raise — a hand-edited project file with malformed widgets
still has to render (unknown types show as deletable stubs).
"""
import secrets

import frontmatter

from app.deps import http_url
from app.services import projects

WIDGET_TYPES = {"note", "link", "crypto_chart", "mining_calc"}
CHART_ASSETS = {"pearl", "bitcoin"}
CHART_RANGES = {1, 7, 30, 90}

# The mining calculator's hashrate range, in TH/s: 1 GH/s up to 1 EH/s
# (thousands of average Kryptex PRL workers). Unbounded, 1e200 rendered
# 200-digit cells and 1e300 overflowed to "inf". The number inputs in
# widget_calc.html and project_card_inline.html use the same min/max.
HASHRATE_MIN_THS = 0.001
HASHRATE_MAX_THS = 1_000_000
HASHRATE_RANGE_TEXT = f"a number from {HASHRATE_MIN_THS:g} to {HASHRATE_MAX_THS:,} TH/s"


def valid_hashrate_ths(value) -> float | None:
    """`value` (a form field, query or config value) as a hashrate in TH/s,
    or None unless it is a number in the supported range. NaN and inf parse
    as floats, but fail the range check."""
    try:
        hashrate = float(value)
    except (TypeError, ValueError):
        return None
    return hashrate if HASHRATE_MIN_THS <= hashrate <= HASHRATE_MAX_THS else None


def parse_widgets(raw: object) -> list[dict]:
    """Coerce a frontmatter `widgets` value into a safe list of widget dicts.
    Entries without an id are dropped (they could never be deleted)."""
    if not isinstance(raw, list):
        return []
    widgets = []
    for entry in raw:
        if not isinstance(entry, dict) or not str(entry.get("id") or "").strip():
            continue
        config = entry.get("config")
        widgets.append({
            "id": str(entry["id"]).strip(),
            "type": str(entry.get("type") or "unknown"),
            "title": str(entry.get("title") or "Untitled"),
            "config": config if isinstance(config, dict) else {},
        })
    return widgets


def get_widgets(slug: str) -> list[dict]:
    return parse_widgets(projects.load_project(slug).get("widgets"))


def _stored_widgets(slug: str, post: frontmatter.Post) -> list:
    """The `widgets:` list as the file has it, for an add or a remove to
    change. Not parse_widgets' cleaned copy: writing that back dropped every
    entry it skips (one without an id, which Hermes writes) and every key it
    doesn't show (Hermes' own `pinned:`, `notes:`). Anything but a list is
    refused: replacing it would lose it."""
    stored = post.get("widgets")
    if stored is None:
        return []
    if not isinstance(stored, list):
        raise ValueError(
            f"{slug}.md has a `widgets:` entry that isn't a list, so widgets can't be added or removed here "
            "without losing it. Fix it in the file first."
        )
    return stored


def _validated_config(wtype: str, config: dict) -> dict:
    if wtype == "note":
        text = str(config.get("text") or "").strip()
        if not text:
            raise ValueError("A note needs some text.")
        return {"text": text}
    if wtype == "link":
        # The same rule the card renders with, so a saved link always opens
        # ("http://" alone used to save, then show as "Link blocked").
        url = http_url(config.get("url"))
        if not url:
            raise ValueError(
                "A link needs a full URL that starts with http:// or https://, like https://example.com."
            )
        return {"url": url}
    if wtype == "crypto_chart":
        assets = [a for a in config.get("assets") or [] if a in CHART_ASSETS]
        if not assets:
            raise ValueError("Pick at least one asset (PEARL or Bitcoin) for the chart.")
        try:
            days = int(config.get("range") or 7)
        except (TypeError, ValueError):
            days = 7
        return {"assets": assets, "range": days if days in CHART_RANGES else 7}
    if wtype == "mining_calc":
        hashrate = valid_hashrate_ths(config.get("default_hashrate_ths") or 1.0)
        if hashrate is None:
            raise ValueError(f"The default hashrate must be {HASHRATE_RANGE_TEXT}.")
        return {"default_hashrate_ths": hashrate}
    raise ValueError("Pick a widget type from the list.")


def add_widget(slug: str, wtype: str, title: str, config: dict) -> str:
    """Validate, append and persist a widget. Returns the new widget id."""
    title = title.strip()
    if not title:
        raise ValueError("Give the widget a title.")
    with projects.project_lock(slug):
        post = projects.load_project(slug)
        widget = {
            "id": secrets.token_hex(4),
            "type": wtype,
            "title": title,
            "config": _validated_config(wtype, config),
        }
        post["widgets"] = [*_stored_widgets(slug, post), widget]
        projects._write_project(slug, post)
    return widget["id"]


STALE_WIDGET = "That widget was changed elsewhere; these are the current widgets, try again."


def delete_widget(slug: str, widget_id: str, nth: int = 0, expected: str | None = None,
                  twins: int | None = None) -> None:
    """Remove a widget. One already removed (in another tab, by Hermes) counts
    as removed: what was asked for is done, so it is no error.

    Ids are random, but Hermes can copy an entry, id and all. Two that share
    an id both went at one ✕; then the first went, whichever ✕ was clicked,
    and with it what only it held (Hermes' `notes:`). So the ✕ names its
    entry: `nth` is which of those with its id it is (0 for the first, as
    parse_widgets lists them), `expected` its title and `twins` how many had
    that id: with one of two gone, the other is where it was. One that no longer
    matches (renamed, moved or removed elsewhere) is refused (STALE_WIDGET),
    and the card shows the widgets as they are now. A request without a title
    (a page from before this check) still removes a widget whose id no other
    entry has."""
    with projects.project_lock(slug):
        post = projects.load_project(slug)
        stored = _stored_widgets(slug, post)
        same_id = [
            i for i, entry in enumerate(stored)
            if isinstance(entry, dict) and str(entry.get("id") or "").strip() == widget_id
        ]
        if not same_id:
            return
        if twins is not None and twins != len(same_id):
            raise ValueError(STALE_WIDGET)
        if expected is None:
            if len(same_id) > 1:
                raise ValueError(STALE_WIDGET)
            index = same_id[0]
        else:
            index = same_id[nth] if 0 <= nth < len(same_id) else None
            # The title as parse_widgets reads it, which is what the card showed.
            if index is None or str(stored[index].get("title") or "Untitled").strip() != expected.strip():
                raise ValueError(STALE_WIDGET)
        post["widgets"] = stored[:index] + stored[index + 1:]
        projects._write_project(slug, post)
