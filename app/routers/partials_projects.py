"""Projects-page partials: the /projects card grid, inline-expandable project
cards, and the live widget fragments (crypto chart, PEARL mining calculator)."""
import time

from fastapi import APIRouter, Request

from app.deps import templates
from app.services import crypto
from app.services.projects import SLUG_RE, ProjectUnreadable, get_project_detail, list_projects, unreadable_entry
from app.services.widgets import CHART_RANGES, HASHRATE_RANGE_TEXT, valid_hashrate_ths

router = APIRouter(prefix="/partials")


def render_projects_page(request: Request):
    return templates.TemplateResponse(request, "partials/projects_page.html", {
        "projects": list_projects(),
    })


def _render_projects_change(request: Request, **context):
    """The answer to an action that adds or takes out one /projects card
    (partials/projects_page_change.html). It used to re-render the whole grid,
    which collapsed every other open card and dropped what was typed in it."""
    return templates.TemplateResponse(request, "partials/projects_page_change.html", {
        "projects": list_projects(),
        "oob": True,
        **context,
    })


def render_project_created(request: Request, slug: str, name: str):
    """Quick create on /projects: the new card goes in before the first card
    shown that sorts after it (list_projects sorts by file name), or at the
    end, and takes focus, which scrolls it into view; the page says
    "Created “<name>”" (role=status), like the Hermes list, and the New
    Project modal comes back closed and empty."""
    projects = list_projects()
    # A file listed under a name that isn't a slug has no data-project.
    following = [p["slug"] for p in projects
                 if not p.get("misnamed") and f"{p['slug']}.md" > f"{slug}.md"]
    response = _render_projects_change(request, projects=projects, project=get_project_detail(slug),
                                       focus_project=slug, created=name)
    # htmx swaps at the first match in the page: a card created elsewhere
    # since the page loaded is not there, and is skipped.
    response.headers["HX-Retarget"] = ", ".join(
        [*(f'#projects-grid [data-project="{s}"]' for s in following), "#projects-grid-end"]
    )
    response.headers["HX-Reswap"] = "beforebegin"
    return response


def render_project_removed(request: Request, slug: str, error: str | None = None):
    """Delete project on /projects: nothing in place of its card (the button
    targets it); focus goes to the card now in its place, or after the last
    one to "+ New Project" (static/js/project-card.js). A refused delete
    leaves the card, and says why in the card's own error slot (out of band),
    with focus: at the top of the page, a card far down a phone's page said
    it out of sight, and focus stayed on Delete. A slug no card can have
    (a request made by hand) is refused on the page's status line."""
    if error is None:
        return _render_projects_change(request)
    if SLUG_RE.match(slug):
        response = _render_projects_change(request, refused_slug=slug, refused=error)
    else:
        response = _render_projects_change(request, action_error=error)
    response.headers["HX-Reswap"] = "none"
    return response


PROJECT_GONE = ("That project no longer exists — it may have been deleted in another tab or by Hermes. "
                "The list has been updated.")


def render_project_gone(request: Request):
    """In place of a /projects card whose project was deleted elsewhere
    (another tab, Hermes) while the card was open, for any action on it
    (expand, collapse, a task edit, a widget): nothing, and the page says so,
    with focus on that message. A card that said "Project not found." stayed
    in the grid with nothing to dismiss it, and focus fell to <body>. Like the
    project modal's own message (project_detail.html). Only this card goes:
    the whole grid re-rendered collapsed every other open card."""
    response = _render_projects_change(request, action_error=PROJECT_GONE, focus_error=True)
    # The card, or the error card in its place (main.py unhandled_error).
    response.headers["HX-Retarget"] = "closest .project-card"
    response.headers["HX-Reswap"] = "outerHTML"
    return response


def render_project_unreadable(request: Request, slug: str, error: ProjectUnreadable):
    """In place of a /projects card whose file can't be read (any more), for
    any action on it: the read-only card the list shows for such a file
    (partials/project_card_unreadable.html), with focus on what is wrong. It
    used to be taken out as if deleted (render_project_gone)."""
    response = templates.TemplateResponse(request, "partials/project_card_unreadable.html", {
        "p": unreadable_entry(slug, error.file_name, str(error)),
        "focus_error": True,
    })
    response.headers["HX-Retarget"] = "closest .project-card"
    response.headers["HX-Reswap"] = "outerHTML"
    return response


def render_project_card(request: Request, slug: str, expanded: bool,
                        error: str | None = None, focus_widget_add: bool = False,
                        focus_widget: str | None = None, focus_error: bool = False):
    try:
        project = get_project_detail(slug)
    except ProjectUnreadable as e:
        return render_project_unreadable(request, slug, e)
    if project is None:
        return render_project_gone(request)
    return templates.TemplateResponse(request, "partials/project_card_inline.html", {
        "project": project,
        "expanded": expanded,
        "action_error": error,
        "focus_widget_add": focus_widget_add,
        "focus_widget": focus_widget,
        "focus_error": focus_error,
    })


WIDGET_GONE = ("That widget no longer exists — it may have been removed in another tab or by Hermes. "
               "The card has been updated.")


def render_widget_gone(request: Request, slug: str):
    """For a chart range or the calculator's Update on a widget removed
    elsewhere: its whole card, re-rendered without it, saying so, with focus
    on that message, as a stale widget ✕ re-renders the card. "Widget not
    found." went into the dead widget, and focus fell to <body>."""
    response = render_project_card(request, slug, expanded=True, error=WIDGET_GONE, focus_error=True)
    response.headers["HX-Retarget"] = "closest .project-card"
    response.headers["HX-Reswap"] = "outerHTML"
    return response


@router.get("/projects-page")
def projects_page_partial(request: Request):
    return render_projects_page(request)


@router.get("/projects/{slug}/inline")
def project_card_inline(request: Request, slug: str, expanded: int = 0):
    return render_project_card(request, slug, expanded=bool(expanded))


def _find_widget(slug: str, widget_id: str) -> dict | None:
    try:
        project = get_project_detail(slug)
    except ProjectUnreadable:
        return None  # its card says so (render_widget_gone → render_project_card)
    if project is None:
        return None
    return next((w for w in project["widgets"] if w["id"] == widget_id), None)


def _fmt_updated(ts: float | None) -> str:
    """When data was fetched: the time for today's data, else the date and
    time. Last good (stale) data never expires, so yesterday's chart read
    as if fetched today."""
    if not ts:
        return ""
    when = time.localtime(ts)
    if when[:3] == time.localtime()[:3]:  # same year, month and day
        return time.strftime("%H:%M:%S", when)
    return time.strftime("%Y-%m-%d %H:%M", when)


@router.get("/projects/{slug}/widgets/{widget_id}/chart")
def widget_chart(request: Request, slug: str, widget_id: str, days: int = 0):
    widget = _find_widget(slug, widget_id)
    if widget is None:
        return render_widget_gone(request, slug)
    if days not in CHART_RANGES:
        days = widget["config"].get("range", 7)
        days = days if days in CHART_RANGES else 7
    assets = []
    fetched_at = None
    configured = widget["config"].get("assets")
    for key in configured if isinstance(configured, list) else []:
        info = crypto.ASSETS.get(key) if isinstance(key, str) else None
        if info is None:
            continue
        chart = crypto.get_market_chart(key, days)
        assets.append({
            "key": key,
            "label": info["label"],
            "ok": chart is not None,
            "price": chart["price"] if chart else None,
            "change_pct": chart["change_pct"] if chart else None,
            "points": crypto.svg_polyline_points(chart["series"]) if chart else "",
            "source": chart["source"] if chart else None,
            # The last good data, shown while live fetches fail.
            "stale": bool(chart and chart["stale"]),
            "updated": _fmt_updated(chart["fetched_at"]) if chart else "",
        })
        if chart and not chart["stale"]:
            fetched_at = chart["fetched_at"]
    return templates.TemplateResponse(request, "partials/widget_chart.html", {
        "slug": slug,
        "widget": widget,
        "assets": assets,
        "days": days,
        "ranges": sorted(CHART_RANGES),
        "updated": _fmt_updated(fetched_at),
    })


@router.get("/projects/{slug}/widgets/{widget_id}/calc")
def widget_calc(request: Request, slug: str, widget_id: str,
                hashrate_ths: str = ""):
    # A str, not a float: an emptied hashrate field sent "" and FastAPI's 422
    # was silently dropped by htmx, so "Update" did nothing.
    widget = _find_widget(slug, widget_id)
    if widget is None:
        return render_widget_gone(request, slug)
    # A hand-edited config can hold anything; it falls back to 1 TH/s.
    default = valid_hashrate_ths(widget["config"].get("default_hashrate_ths")) or 1.0
    hashrate = valid_hashrate_ths(hashrate_ths) if hashrate_ths.strip() else default
    input_error = None
    if hashrate is None:
        input_error = f"Hashrate must be {HASHRATE_RANGE_TEXT}; showing the default hashrate."
        hashrate = default
    estimate = crypto.estimate_pearl_mining(hashrate)
    return templates.TemplateResponse(request, "partials/widget_calc.html", {
        "slug": slug,
        "widget": widget,
        "est": estimate,
        "input_error": input_error,
        "updated": _fmt_updated(estimate["fetched_at"]),
        "price_updated": _fmt_updated(estimate.get("pearl_price_fetched_at")),
    })
