import hashlib
import logging
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import agents, board_tokens
from app.agent_views import describe, page_agents
from app.config import STATIC_DIR
from app.deps import ASSET_VERSION, templates
from app.errors import section_error_message
from app.logging_config import configure_logging
from app.routers import (
    actions,
    actions_economics,
    actions_repos,
    board_api,
    board_send,
    chat,
    chat_btw,
    chat_files,
    claude_api,
    partials_board,
    partials_economics,
    partials_home,
    partials_hermes,
    partials_projects,
    partials_repos,
    widgets_api,
)
from app.services.hermes_side_commands import start_pruning_exports, stop_pruning_exports, sweep_exports_left_behind

configure_logging()
logger = logging.getLogger(__name__)

# The cards that swap themselves out (X-Dashboard-Swap), by the class each
# names in X-Dashboard-Card. An error card in one's place carries it.
SELF_SWAPPING_CARDS = {"repo-card", "project-card"}


def no_store_html(app: ASGIApp) -> ASGIApp:
    """Pages and htmx partials must never come from the HTTP cache: on Back
    (a back_forward navigation) the browser reused a cached Home and its
    partials without asking the server, so a just-dispatched suggestion showed
    "Do it" again. no-store (unlike no-cache) also applies to history loads."""

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await app(scope, receive, send_no_store)

    return middleware


def fresh_assets_on_navigation(app: ASGIApp) -> ASGIApp:
    """A tab opened before a deploy loads the new scripts and stylesheet on
    its next navigation.

    The pages are hx-boosted: a click on a link swaps the new page's body into
    the tab and loads nothing in <head> again. After a deploy that left a tab
    showing new markup over the scripts it was opened with (the chat's Attach
    button with no script behind it: it did nothing). Every htmx request says
    which assets its tab loaded (X-Asset-Version, in hx-headers on <body>,
    which a boosted swap leaves as it was). A boosted navigation from a tab
    whose assets are not the current ones, or that names none (it was opened
    before this), is answered with HX-Redirect to the same address, which
    htmx makes a full page load. Only navigations: a stale tab's sections and
    actions go on working, so nothing typed or running is lost to a reload.
    """

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "GET" and ASSET_VERSION:
            headers = Headers(scope=scope)
            if headers.get("hx-boosted") == "true" and headers.get("x-asset-version") != ASSET_VERSION:
                query = scope.get("query_string", b"").decode("latin-1")
                target = quote(scope["path"]) + (f"?{query}" if query else "")
                response = Response(headers={"HX-Redirect": target, "Cache-Control": "no-store"})
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return middleware


def mirrors_are_read_only(app: ASGIApp) -> ASGIApp:
    """Nothing is ever done to a mirror agent (app/agents.py): it is another
    machine's Hermes, shown from a copy. A request that would act (anything
    but a GET) and names one in ?agent= is refused before it reaches a route:
    acted on, it would change the local agent under the other one's name.
    Starting a pull of its copy has a route of its own, with the agent in
    the path (/actions/agents/<id>/sync)."""

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD"):
            from urllib.parse import parse_qs

            named = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("agent", [""])[-1]
            if named and named != agents.local_agent().id:
                response = PlainTextResponse(
                    "This agent is shown read-only: nothing can be changed for it here.", status_code=405,
                )
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return middleware


# What a request that changes nothing is sent with: never refused below.
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# Sec-Fetch-Site values of a request the dashboard's own pages made, or the
# user made by hand (an address typed, a bookmark).
OWN_SITE = ("same-origin", "none")


def _from_another_site(headers: Headers) -> bool:
    """Whether a browser sent this request for a page of another site (or of
    another port of this host: staging beside prod is "same-site", and still
    another origin). Decided by Sec-Fetch-Site, which every current browser
    sends, else by Origin against Host; "null" (a sandboxed frame, a
    data: page) is another site. A request with neither header did not come
    from a web page: the Claude Stop hook (deploy/claude-report-hook.py),
    the importers and curl send none."""
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site.lower() not in OWN_SITE
    origin = headers.get("origin")
    if origin is None:
        return False
    try:
        origin_host = urlsplit(origin).netloc.lower()
    except ValueError:
        return True
    return origin == "null" or not origin_host or origin_host != headers.get("host", "").lower()


def from_own_page(headers: Headers) -> bool:
    """Whether a page of the dashboard sent this request, by the rule above,
    except that one with neither header is not: what only the page may do
    (deleting a Board card for good, actions.board_card_delete) is refused to
    a script that sends none, as the hook, the importers and curl do. A
    script can send them all the same: with Board tokens on, operator_sent
    asks for more."""
    if headers.get("sec-fetch-site") is None and headers.get("origin") is None:
        return False
    return not _from_another_site(headers)


def operator_sent(headers: Headers) -> bool:
    """With Board tokens on, whether the Board's operator sent this request:
    with the operator's Board token (a script of the owner's), or from a page
    of the dashboard signed in as the operator (board_tokens.sign_in). The
    page's own headers prove nothing by themselves, and a session cookie
    sent by no page of the dashboard is refused too. Never with tokens off."""
    if board_tokens.is_operator(headers.get("authorization")):
        return True
    session = cookie_parser(headers.get("cookie", "")).get(board_tokens.SESSION_COOKIE)
    return from_own_page(headers) and board_tokens.is_operator_session(session)


def same_origin_actions_only(app: ASGIApp) -> ASGIApp:
    """A page of another site must not act here. An ordinary HTML form on any
    page the browser opens can POST to the dashboard, and the browser sends
    it without asking (no CORS preflight): Delete project, Apply's gateway
    restart, a chat send. So every request but a GET, HEAD or OPTIONS that a
    browser sent from another origin is refused (403) before it reaches a
    route, and logged (its method, path and origin, never its body). The
    pages' own requests are same-origin; the hx-confirm prompts stay a UI
    nicety, not the guard."""

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = Headers(scope=scope)
            if _from_another_site(headers):
                logger.warning(
                    "Refused a cross-site %s %s (Origin: %.200r, Sec-Fetch-Site: %.40r)",
                    scope["method"], scope["path"][:200], headers.get("origin"), headers.get("sec-fetch-site"),
                )
                response = PlainTextResponse("Refused: this request came from another site.", status_code=403)
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return middleware


# The operator's sign-in and sign-out on the Board page (actions.py): the
# token sent proves the one, and the other ends only the session it is sent with.
BOARD_SIGN_IN_PATHS = ("/actions/board/sign-in", "/actions/board/sign-out")
BOARD_OPERATOR_ONLY = ("Refused: with Board tokens on, only the operator changes the Board: sign in on the "
                       "Board page, or send the operator's Board token.")
BOARD_SIGN_IN_FIRST = "Sign in as the operator (at the top of the page) to change the Board."


def _operator_only(scope: Scope) -> Response:
    """A Board action refused for want of the operator. To a script, in plain
    text; to the page, a note chat.js puts where the action's errors go
    (X-Dashboard-Error), and the sign-in box reloads (board-operator-changed)
    so it offers the sign-in if the session is over."""
    if not Headers(scope=scope).get("hx-request"):
        return PlainTextResponse(BOARD_OPERATOR_ONLY, status_code=403)
    return templates.TemplateResponse(
        Request(scope), "partials/board_operator_refused.html", {"message": BOARD_SIGN_IN_FIRST},
        status_code=403, headers={"X-Dashboard-Error": "1", "HX-Trigger": "board-operator-changed"},
    )


def board_actions_are_the_pages(app: ASGIApp) -> ASGIApp:
    """With Board tokens on (app/board_tokens.py), the Board page's actions
    (/actions/board/…) are the operator's only (operator_sent): signed in on
    the page, or with the operator's token. The API holds an agent to its own
    id, and a script that sent the page's own requests instead would get
    round it: a move back to Open strips another agent's claim, and a delete
    is for good. Refused (403) before a route runs, and logged (its method
    and path). Off, they go through as before."""

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] == "http" and scope["method"] not in SAFE_METHODS
                and scope["path"].startswith("/actions/board/") and scope["path"] not in BOARD_SIGN_IN_PATHS
                and board_tokens.enabled()):
            if not operator_sent(Headers(scope=scope)):
                logger.warning("Refused a %s %s with Board tokens on: the operator didn't send it",
                               scope["method"], scope["path"][:200])
                await _operator_only(scope)(scope, receive, send)
                return
        await app(scope, receive, send)

    return middleware


app = FastAPI(title="Hermes OS Dashboard")
app.add_middleware(mirrors_are_read_only)
app.add_middleware(no_store_html)
app.add_middleware(fresh_assets_on_navigation)
# After the cross-site guard below: a request from another site is refused there, as before.
app.add_middleware(board_actions_are_the_pages)
# Last added, so first to run: nothing else sees a request it refuses.
app.add_middleware(same_origin_actions_only)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(partials_home.router)
app.include_router(partials_hermes.router)
app.include_router(partials_projects.router)
app.include_router(partials_repos.router)
app.include_router(chat.router)
app.include_router(chat_btw.router)
app.include_router(chat_files.router)
app.include_router(actions.router)
app.include_router(claude_api.router)
app.include_router(widgets_api.router)
app.include_router(partials_board.router)
app.include_router(board_api.router)
app.include_router(board_send.router)
app.include_router(partials_economics.router)
app.include_router(actions_economics.router)
app.include_router(actions_repos.router)

# A restart forgets every /export link, so the archives the last run left
# can't be downloaded any more: they go as the dashboard starts (uvicorn
# runs this before it serves; a TestClient only inside `with`).
app.router.add_event_handler("startup", sweep_exports_left_behind)
# And those whose links expire while it runs go on a timer, which stops with it.
app.router.add_event_handler("startup", start_pruning_exports)
app.router.add_event_handler("shutdown", stop_pruning_exports)


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """HTMX doesn't swap 5xx responses, so a failing section used to stay a
    shimmering skeleton forever. A section's HX request gets a small error
    card instead, and an action's a note (chat.js shows responses that carry
    X-Dashboard-Error). Starlette still re-raises the exception afterwards,
    so it is logged as before."""
    if not request.headers.get("HX-Request"):
        return PlainTextResponse("Internal Server Error", status_code=500)
    if request.method != "GET":
        # An action (a task tick, add or remove, Delete project, a setting)
        # wasn't done. Swapped into its target, the section's error card took
        # the place of the card, the modal or the whole /projects grid it was
        # sent from, with no Retry (an action is never re-sent from an error
        # card) and with the typed text gone. chat.js puts this note in the
        # error slot of the form, card or modal instead, or next to the control.
        return templates.TemplateResponse(
            request,
            "partials/action_error.html",
            {"message": section_error_message(exc).rstrip(" .")},
            status_code=500,
            headers={"X-Dashboard-Error": "1"},
        )
    query = request.url.query
    retry_url = request.url.path + (f"?{query}" if query else "")
    retry_swap = "innerHTML"
    target = request.headers.get("HX-Target", "")
    # A card that swaps itself out (a /projects or /repos card's expand and
    # collapse, hx-swap="outerHTML") is gone once this card takes its place:
    # a Retry aimed at its id found nothing, so it retries in place too. And
    # this card takes the card's class: a Retry answered with "that repo (or
    # project) is gone", retargeted at `closest .repo-card`, found no card to
    # replace, and htmx left this one up for good.
    swapped_out = request.headers.get("X-Dashboard-Swap") == "outerHTML"
    card_class = request.headers.get("X-Dashboard-Card", "") if swapped_out else ""
    if target and not swapped_out:
        retry_target = f"#{target}"
        retry_id = f"{target}-retry"
    else:
        # A target with no id (the Activity feed's "load more" sentinel, a
        # widget's chart) can't be named, and that left its card without a
        # Retry. The card took the target's place, or the place of all it
        # held, so Retry swaps the answer in for the card itself: the page
        # the sentinel asked for is appended after all.
        retry_target = "closest .error-card"
        retry_swap = "outerHTML"
        retry_id = "retry-" + hashlib.sha1(retry_url.encode(), usedforsecurity=False).hexdigest()[:12]
    return templates.TemplateResponse(
        request,
        "partials/error_card.html",
        {
            "message": section_error_message(exc),
            "retry_url": retry_url,
            "retry_target": retry_target,
            "retry_swap": retry_swap,
            "retry_id": retry_id,
            "card_class": card_class if card_class in SELF_SWAPPING_CARDS else "",
        },
        status_code=500,
        headers={"X-Dashboard-Error": "1"},
    )


# FastAPI routes don't answer HEAD on their own (405); uptime checks, link
# previews and `curl -I` use it, so every route in this file answers it too.
@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    return {"ok": True}


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
def favicon():
    # base.html links the icon; this covers clients that only probe the root.
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@app.api_route("/", methods=["GET", "HEAD"])
def home(request: Request):
    return templates.TemplateResponse(
        request, "home.html", {"active_page": "home"}
    )


@app.api_route("/projects", methods=["GET", "HEAD"])
def projects_page(request: Request):
    return templates.TemplateResponse(
        request, "projects.html", {"active_page": "projects"}
    )


@app.api_route("/repos", methods=["GET", "HEAD"])
def repos_page(request: Request):
    return templates.TemplateResponse(
        request, "repos.html", {"active_page": "repos"}
    )


@app.api_route("/board", methods=["GET", "HEAD"])
def board_page(request: Request):
    # The heading and its New card form are part of the page; the columns
    # load, and reload, on their own (templates/board.html).
    return templates.TemplateResponse(request, "board.html", {
        "active_page": "board", **partials_board.form_context(), **partials_board.operator_context(request),
    })


@app.api_route("/economics", methods=["GET", "HEAD"])
def economics_page(request: Request):
    # One mining section per pool source the ledger lists; the rest of the
    # page is the same whatever it holds (templates/economics.html).
    return templates.TemplateResponse(request, "economics.html", {
        "active_page": "economics", **partials_economics.page_context(),
    })


# What a link into /hermes carries when it is about the local agent's chat:
# a message to put in its box, a chat to open, a project or a daily action
# to work on (chat.js reads the first four off the address).
LOCAL_CHAT_PARAMS = ("prefill", "autosend", "session", "project", "daily_action", "new_project")


def _hermes_without_agent(request: Request) -> RedirectResponse:
    kept = [(key, value) for key, value in request.query_params.multi_items() if key != "agent"]
    query = "&".join(f"{quote(key)}={quote(value)}" for key, value in kept)
    return RedirectResponse("/hermes" + (f"?{query}" if query else ""), status_code=303)


@app.api_route("/hermes", methods=["GET", "HEAD"])
def hermes(request: Request, project: str = "", daily_action: str = "", new_project: str = "", agent: str = ""):
    from app.services.autosend import may_autosend
    from app.services.hermes_command_catalog import get_command_catalog, registry_refresh_pending
    from app.services.projects import ProjectUnreadable, get_project_detail

    # ?agent=<id> shows a mirror agent, read-only, on a page of its own. The
    # choice lives in the address alone: every link into this page from the
    # others is about the local agent's chat, so one of those, an agent that
    # isn't listed, or the local agent's own id gets the local page.
    if agent:
        try:
            viewed = agents.get_agent(agent)
        except agents.UnknownAgent:
            return _hermes_without_agent(request)
        if not viewed.is_mirror or any(request.query_params.get(key) for key in LOCAL_CHAT_PARAMS):
            return _hermes_without_agent(request)
        return templates.TemplateResponse(request, "hermes_mirror.html", {
            "active_page": "hermes", "agents": page_agents(), "agent": describe(viewed), "read_only": True,
        })

    # The chat carries the project's slug; each send builds its context from
    # the project as it is then (chat_send). A Daily Overview hand-off goes
    # with none (chat_send drops it), so its page names none either: a
    # project in its link came from whoever made the link.
    try:
        active_project = get_project_detail(project) if project and not daily_action else None
    except ProjectUnreadable:
        active_project = None  # no context to give: the chat opens without it
    slash_commands = get_command_catalog()
    return templates.TemplateResponse(
        request,
        "hermes.html",
        {
            "active_page": "hermes",
            "agents": page_agents(),
            "agent": describe(agents.local_agent()),
            "daily_action": daily_action,
            # Only a link the dashboard made sends its ?prefill= by itself
            # (app/services/autosend.py): chat.js reads this off the form.
            "autosend": may_autosend(request.query_params),
            "active_project": active_project,
            "slash_commands": slash_commands,
            # Served from a stale export (days old after an idle stretch or a
            # `hermes update`) while Hermes's list is read again: chat.js then
            # takes the fresh one from GET /chat/commands.
            "slash_commands_stale": registry_refresh_pending(),
            # ?new_project=plan (/projects' "Plan with Hermes →") opens the
            # New Project modal at its goal (partials/projects.html).
            "plan_project": new_project == "plan",
        },
    )
