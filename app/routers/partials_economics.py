"""Economics-page partials: the balance, each pool source's mining card, the
costs list and the income list (app/services/economics.py, moneroocean.py,
hashrate_chart.py), and the add and edit dialogs.

The three services are looked up on their modules at every call (never a
name imported at load), so a test, or a module being rebuilt beside this
one, can put its own answers in their place.

A dialog loads into #econ-modal (templates/economics.html), outside every
section a poll swaps: a refresh never closes one or loses what was typed.
"""
import hashlib
import logging
import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Request

from app.deps import templates
from app.errors import section_error_message
from app.services import agent_sync, economics, hashrate_chart, moneroocean

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/partials")

# A mining card's own address and the section it swaps, per pool source
# (an income row's id). templates/partials/economics_chart.html builds its
# range buttons from them, as `mining_url` and `mining_target`.
MINING_URL = "/partials/economics/mining/{source_id}"
MINING_TARGET = "#sec-econ-mining-{source_id}"
# A row id as economics.load() gives it: anything else in the address names
# no source, and never reaches a URL or an id on the page.
ROW_ID = re.compile(r"[a-z0-9-]{1,32}")
# The name a pool source gets when none is typed: the card's title names
# the source only when it has another.
DEFAULT_POOL_NAME = "Monero pool mining"
# How often an amount recurs, as the dialogs' select says it.
CADENCE_LABELS = {"daily": "Every day", "weekly": "Every week", "monthly": "Every month", "yearly": "Every year"}
DEFAULT_CADENCE = "monthly"


def page_context() -> dict:
    """What templates/economics.html needs beyond its sections (main.py)."""
    return {"pool_sources": economics.pool_sources()}


# ---------- the ledger's cards ----------


def render_card(request: Request, name: str, *, changed: bool = False, focus: str = "",
                close_dialog: bool = False):
    """The balance, costs or income card (`name`). The answer to an action
    also says the ledger changed (`changed`: the other cards reload on
    economics-changed), closes the dialog it came from (`close_dialog`) and
    names the control focus goes to (`focus`: an id the card renders with
    autofocus)."""
    headers = {"HX-Trigger": "economics-changed"} if changed else {}
    return templates.TemplateResponse(request, f"partials/economics_{name}.html", {
        "balance": economics.get_balance(),
        "focus": focus,
        "close_dialog": close_dialog,
    }, headers=headers)


@router.get("/economics/balance")
def balance(request: Request):
    return render_card(request, "balance")


@router.get("/economics/costs")
def costs(request: Request):
    # The "AI usage tracked by Hermes" row counts the mirrors' copies too.
    # One of the tab's polls is enough to keep them current; it never waits.
    agent_sync.ensure_all_fresh()
    return render_card(request, "costs")


@router.get("/economics/income")
def income(request: Request):
    return render_card(request, "income")


# ---------- a pool source's mining card ----------


def mining_href(source_id: str, hours: int, worker: str) -> str:
    """The card's address for a range and a device. Its poll, its device
    buttons and the chart's range buttons all ask in this one form, quoted as
    Jinja's urlencode quotes. chat.js drops an answer whose address isn't the
    one picked last (data-pick): the poll asks again exactly what the card
    was asked, a device gone since included (build_chart draws none), or
    every poll after that pick was dropped and the card froze."""
    return f"{MINING_URL.format(source_id=source_id)}?hours={hours}&worker={quote(worker, safe='/')}"


def _date(ts: float, now: float) -> str:
    """"Oct 8", and the year too when it isn't this one."""
    when = time.localtime(ts)
    day = f"{time.strftime('%b', when)} {when.tm_mday}"
    return day if when.tm_year == time.localtime(now).tm_year else f"{day}, {when.tm_year}"


def _ago(ts: float | None, now: float) -> str:
    """How long ago, as a device's last share is read: "3 min ago", "2 h
    ago", then the date; "" for never."""
    if not ts:
        return ""
    seconds = max(0.0, now - ts)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"on {_date(ts, now)}"


def _clock(ts: float | None, now: float) -> str:
    """When the pool was asked: the time today, the date and time before.
    The last good answer is kept while the pool is down, so yesterday's
    figures must not read as today's."""
    if not ts:
        return ""
    when = time.localtime(ts)
    if when[:3] == time.localtime(now)[:3]:
        return time.strftime("%H:%M", when)
    return f"{_date(ts, now)}, {time.strftime('%H:%M', when)}"


def _pick_id(source_id: str, name: str) -> str:
    """A device button's id: the same at every refresh whatever order the
    devices come in, so htmx hands focus back to the button clicked, and
    safe whatever the device is called."""
    return f"econ-{source_id}-pick-{hashlib.sha1(name.encode('utf-8')).hexdigest()[:10]}"


def _devices(snapshot: dict, history: dict | None, source_id: str, hours: int, worker: str,
             now: float) -> list[dict]:
    series = (history or {}).get("workers") or {}
    return [{
        "name": device["name"],
        "online": device["online"],
        "hashrate": device["hashrate"],
        "last_share": _ago(device["last_share_at"], now),
        "valid_shares": device["valid_shares"],
        "invalid_shares": device["invalid_shares"],
        "sparkline": hashrate_chart.sparkline_points(series.get(device["name"]) or [], hours, now=now)
        if history else "",
        "picked": device["name"] == worker,
        "pick_id": _pick_id(source_id, device["name"]),
        # Pressed again, the button hides the device: the card without one.
        "pick_url": mining_href(source_id, hours, "" if device["name"] == worker else device["name"]),
    } for device in snapshot["workers"]]


def _times(a, b):
    """a x b, or None when either is missing."""
    return None if a is None or b is None else a * b


def _seen(estimate: dict | None) -> str:
    """"Seen mining for 2 of the last 24 hours" when the history covers only
    part of the estimate's window (the time it doesn't cover counts as 0
    H/s in the average); "" when it covers it all, to the hour."""
    if not estimate:
        return ""
    hours = estimate["hours"]
    seen = estimate.get("coverage", 1.0) * hours
    if round(seen) >= hours:
        return ""
    amount = str(round(seen)) if seen >= 1 else f"{max(1, round(seen * 60))} min"
    return f"Seen mining for {amount} of the last {hours:g} hours"


def _mining_card(source: dict, source_id: str, hours: int, worker: str, now: float) -> dict:
    """What the card shows of one pool source; "chart" for the chart partial.
    The wallet's stats (the snapshot), its history and the estimate are asked
    for on their own: the card is unavailable only when all three are
    missing, and without the stats it keeps the chart and the estimate and
    says only the wallet's current figures are missing ("no_stats"). A
    history that couldn't be read ("no_history") is not one without
    hashrate, nor is a range that the last good one doesn't reach: an empty
    chart says so ("no_chart")."""
    wallet = source["wallet"]
    snapshot = moneroocean.get_pool_snapshot(wallet)
    history = moneroocean.get_hashrate_history(wallet)
    estimate = moneroocean.get_mining_estimate(wallet, economics.ESTIMATE_HOURS)
    if snapshot is None and history is None and estimate is None:
        return {"unavailable": True, "chart": None}
    shown = {
        "unavailable": False,
        "chart": hashrate_chart.build_chart(history, hours, now=now, worker=worker),
        "snapshot": snapshot,
        "estimate": estimate,
        "month_usd": _times(estimate["usd_day"], economics.DAYS_PER_MONTH) if estimate else None,
        "seen": _seen(estimate),
        "no_stats": moneroocean.NO_STATS if snapshot is None else "",
        "no_history": moneroocean.NO_HISTORY if history is None else "",
        "no_chart": moneroocean.NO_HISTORY if history is None or history["stale"] else "",
        "errors": snapshot["errors"] if snapshot else [],
        # When what is shown was fetched: the stats, else the history.
        "updated": _clock((snapshot or history or {}).get("fetched_at"), now),
        "stale": bool((snapshot and snapshot["stale"]) or (history and history["stale"])
                      or (estimate and estimate["stale"])),
    }
    if snapshot is None:
        return shown
    price = snapshot["xmr_usd"]
    threshold = snapshot["payout_threshold_xmr"]
    pending = snapshot["pending_xmr"]
    return {
        **shown,
        "devices": _devices(snapshot, history, source_id, hours, worker, now),
        "pending_usd": _times(pending, price),
        "paid_usd": _times(snapshot["paid_xmr"], price),
        "pending_pct": pending / threshold * 100 if pending is not None and threshold else None,
        "last_payout": _date(snapshot["payments"][0]["at"], now) if snapshot["payments"] else "",
    }


def _mining_gone(request: Request):
    """A source no longer in the ledger: said once, with no poll."""
    return templates.TemplateResponse(request, "partials/economics_mining.html", {"card": {"gone": True}})


@router.get("/economics/mining/{source_id}")
def mining(request: Request, source_id: str, hours: int = hashrate_chart.DEFAULT_RANGE, worker: str = ""):
    hours = hashrate_chart.valid_range(hours)
    if not ROW_ID.fullmatch(source_id):
        return _mining_gone(request)
    context = {
        "chart": None,
        "chart_id": source_id,
        "mining_url": MINING_URL.format(source_id=source_id),
        "mining_target": MINING_TARGET.format(source_id=source_id),
    }
    card = {"gone": False, "source_id": source_id, "source": None, "default_name": DEFAULT_POOL_NAME,
            "self_url": mining_href(source_id, hours, worker)}
    try:
        # Rendered in here too, as the Cost card is (partials_home.cost): a
        # figure the card can't format raises from the render.
        source = economics.find_pool_source(source_id)
        if source is None:
            return _mining_gone(request)
        shown = _mining_card(source, source_id, hours, worker, time.time())
        chart = shown.pop("chart")
        return templates.TemplateResponse(request, "partials/economics_mining.html", {
            **context, "chart": chart, "card": {**card, "source": source, **shown},
        })
    except Exception as exc:
        # The card keeps its poll and its Retry around the error, so it comes
        # back by itself once the pool answers again. The shared error card
        # would have replaced both, and the card stayed broken until a reload.
        logger.exception("Mining card: couldn't load pool source %s", source_id)
        card["error"] = section_error_message(exc)
    return templates.TemplateResponse(request, "partials/economics_mining.html", {**context, "card": card})


# ---------- the dialogs ----------


def amount_text(amount) -> str:
    """An amount as its field shows it: 20.00, or every digit it was saved
    with (0.125), never 2e-05."""
    if amount is None:
        return ""
    if round(amount, 2) == amount:
        return f"{amount:.2f}"
    return format(amount, "f").rstrip("0")


def _cadences() -> list[dict]:
    return [{"value": cadence, "label": CADENCE_LABELS.get(cadence, cadence.capitalize())}
            for cadence in economics.CADENCES]


def render_dialog(request: Request, form: dict, *, changed: bool = False):
    """A dialog (partials/economics_dialog.html) in #econ-modal. `form`:
    "kind" (cost, income, pool, pool-edit), "heading", "action" and
    "target" (where it posts and what it swaps), "submit", "opener" (the
    control focus goes back to), "row" (the row it edits) or None.
    `changed`: the ledger moved under it (a row gone), so the cards reload."""
    headers = {"HX-Trigger": "economics-changed"} if changed else {}
    return templates.TemplateResponse(request, "partials/economics_dialog.html", {
        "form": {"row": None, "gone": False, **form},
        "cadences": _cadences(),
        "default_cadence": DEFAULT_CADENCE,
        "max_name": economics.MAX_NAME,
        "max_note": economics.MAX_NOTE,
        "amount_text": amount_text,
    }, headers=headers)


def _row(rows: list[dict], row_id: str) -> dict | None:
    return next((row for row in rows if row.get("id") == row_id), None)


@router.get("/economics/costs/new")
def cost_new(request: Request):
    return render_dialog(request, {
        "kind": "cost", "heading": "Add cost", "action": "/actions/economics/costs",
        "target": "#sec-econ-costs", "submit": "Add cost", "opener": "econ-cost-add",
    })


@router.get("/economics/costs/{row_id}/edit")
def cost_edit(request: Request, row_id: str):
    row = _row(economics.load()["costs"], row_id) if ROW_ID.fullmatch(row_id) else None
    form = {"kind": "cost", "heading": "Edit cost", "action": f"/actions/economics/costs/{row_id}",
            "target": "#sec-econ-costs", "submit": "Save", "opener": f"econ-cost-{row_id}-edit", "row": row}
    if row is None:
        return render_dialog(request, {**form, "gone": True, "opener": "econ-cost-add"}, changed=True)
    return render_dialog(request, form)


@router.get("/economics/income/new")
def income_new(request: Request):
    return render_dialog(request, {
        "kind": "income", "heading": "Add income", "action": "/actions/economics/income",
        "target": "#sec-econ-income", "submit": "Add income", "opener": "econ-income-add",
    })


@router.get("/economics/income/pool/new")
def pool_new(request: Request):
    return render_dialog(request, {
        "kind": "pool", "heading": "Add pool wallet", "action": "/actions/economics/income/pool",
        "target": "#sec-econ-income", "submit": "Add pool wallet", "opener": "econ-pool-add",
    })


@router.get("/economics/income/{row_id}/edit")
def income_edit(request: Request, row_id: str):
    row = _row(economics.load()["income"], row_id) if ROW_ID.fullmatch(row_id) else None
    form = {"kind": "income", "heading": "Edit income", "action": f"/actions/economics/income/{row_id}",
            "target": "#sec-econ-income", "submit": "Save", "opener": f"econ-income-{row_id}-edit", "row": row}
    if row is None:
        return render_dialog(request, {**form, "gone": True, "opener": "econ-income-add"}, changed=True)
    if row.get("kind") == "moneroocean":
        form.update(kind="pool-edit", heading="Edit pool wallet")
    return render_dialog(request, form)
