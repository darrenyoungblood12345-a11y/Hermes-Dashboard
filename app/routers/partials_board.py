"""The Board tab's sections (services/board.py): the columns, a card's
dialog, its edit form, the archive and the operator's sign-in. The actions
that change a card are in actions.py, and answer with the renders below."""
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request

from app import board_tokens
from app.deps import templates
from app.services import board
from app.services.projects import list_projects

router = APIRouter(prefix="/partials")

GONE = "That card is gone: someone deleted it."
EMPTY_COLUMNS = {
    "open": "Nothing is waiting to be picked up.",
    "claimed": "Nobody has a card in hand.",
    "done": "Nothing finished yet.",
}


def form_context() -> dict:
    """What the card form's selects offer, and the New card form's one-time
    key (board.create_card): Post card sent again posts one card, not two.

    The project picker is optional. A Projects folder that can't be read
    (list_projects raises PermissionError, or another OSError) leaves it with
    no projects and a note: it used to fail the Board page, the Edit dialog
    and the answer to a card already posted."""
    try:
        projects = [project for project in list_projects() if not project.get("unreadable")]
        projects_unread = False
    except OSError:
        projects, projects_unread = [], True
    return {
        "people": board.people(),
        "projects": projects,
        "projects_unread": projects_unread,
        "priorities": board.PRIORITIES,
        "anyone": board.ANYONE,
        "you": board.YOU,
        "create_key": secrets.token_urlsafe(16),
    }


def _count(value: str) -> int:
    return int(value) if value.isdecimal() and len(value) <= 9 else 0


def shown_counts(request: Request) -> dict[str, int]:
    """How many cards each column and the archive show, where the user has
    shown more of them: the page's own address says so (/board?open=200,
    set by each "Show more"), and htmx sends that address with every request
    (HX-Current-URL). So a refresh, the answer to an action (from a column,
    a card's dialog, the archive or the New card form) and a reload all keep
    a list as long as it was. A count that isn't one is left out."""
    query = parse_qs(urlsplit(request.headers.get("HX-Current-URL", "")).query)
    counts = {name: _count((query.get(name) or [""])[-1]) for name in board.PAGED}
    return {name: count for name, count in counts.items() if count}


def render_board(request: Request, *, note: dict | None = None, announce: bool = False,
                 focus_note: bool = False, focus_card: int | None = None, close_modal: bool = False,
                 fresh_head: bool = False, archive_changed: bool = False, retarget: bool = False):
    """The columns. An action passes its `note` (announced once, then kept
    through the refreshes for a while: board.recent_note), where focus goes,
    and what else changes with it: the card dialog closed (`close_modal`),
    the New card form emptied (`fresh_head`), the archive list (`archive_changed`).
    `retarget`: the answer to a request that aimed at the dialog."""
    headers = {}
    if archive_changed:
        headers["HX-Trigger"] = "board-archive-changed"
    if retarget:
        headers.update({"HX-Retarget": "#sec-board", "HX-Reswap": "innerHTML"})
    return templates.TemplateResponse(request, "partials/board.html", {
        **board.board_view(shown_counts(request)),
        "note": note or board.recent_note(),
        "announce": announce,
        "focus_note": focus_note,
        "focus_card": focus_card,
        "close_modal": close_modal,
        "fresh_head": fresh_head,
        "empty": EMPTY_COLUMNS,
        **(form_context() if fresh_head else {}),
    }, headers=headers)


# Why a sign-in was refused, by the word a sign-in posted without htmx sends
# the browser back to the Board with (/board?sign-in=…, actions.board_sign_in):
# the box says it there. Only the word is in the address, never anything typed.
SIGN_IN_REFUSALS = {
    "not-operator": board_tokens.NOT_OPERATOR,
    "unusable": board_tokens.UNUSABLE,
    "no-key": "The dashboard couldn't sign you in: its key can't be read. Its log says why.",
}


def operator_context(request: Request, signed_in: bool | None = None) -> dict:
    """What the operator's sign-in box shows (board_operator.html): nothing
    with Board tokens off; with them on, the sign-in, or that this browser
    is signed in (its session cookie, board_tokens.is_operator_session).
    `signed_in`: what the sign-in or sign-out just answered with says it.
    `refused`: why the sign-in before was, said in the sign-in's form."""
    on = board_tokens.enabled()
    if signed_in is None:
        signed_in = board_tokens.is_operator_session(request.cookies.get(board_tokens.SESSION_COOKIE))
    refused = SIGN_IN_REFUSALS.get(request.query_params.get("sign-in", ""), "")
    return {"operator": {"on": on, "signed_in": on and signed_in, "refused": refused}}


def render_operator(request: Request, *, signed_in: bool | None = None):
    return templates.TemplateResponse(request, "partials/board_operator.html", operator_context(request, signed_in))


def render_card_gone(request: Request):
    """A card deleted while its dialog or a button of it was on screen: the
    dialog closes and the board says so."""
    return render_board(request, note={"message": GONE, "ok": False}, announce=True, focus_note=True,
                        close_modal=True, archive_changed=True, retarget=True)


def render_card_detail(request: Request, card_id: int, *, changed: bool = False, focus: str = ""):
    """A card's dialog. `changed`: the board behind it reloads. `focus`: the
    control a re-rendered dialog opens at (modal.js). Back from the Send
    step, and from its Sent view, asks for the dialog at its send button in
    the address (?focus=send): the one control an address may name."""
    try:
        card = board.present(board.get_card(card_id), detail=True)
    except board.CardNotFound:
        return render_card_gone(request)
    if not focus and request.query_params.get("focus") == "send":
        focus = "send"
    return templates.TemplateResponse(request, "partials/board_card_detail.html", {
        "card": card,
        "people": board.people(),
        "anyone": board.ANYONE,
        "focus": focus,
    }, headers={"HX-Trigger": "board-changed"} if changed else {})


@router.get("/board")
def board_columns(request: Request):
    return render_board(request)


@router.get("/board/operator")
def board_operator(request: Request):
    # The box again, as it stands: after an action was refused for want of
    # the operator (main.board_actions_are_the_pages), it offers the sign-in.
    return render_operator(request)


@router.get("/board/archived")
def board_archived(request: Request):
    archive = board.archived_view(shown_counts(request).get("archived", 0))
    return templates.TemplateResponse(request, "partials/board_archived.html", archive)


@router.get("/board/more/{name}")
def board_more(request: Request, name: str, cursor: str = "", above: str = ""):
    """The next page of a column (by its status) or of the archive, in place
    of its "Show more" button and with the next one under it. The page's
    address then says how many cards the list shows (shown_counts)."""
    if name not in board.PAGED:
        raise HTTPException(404)
    page = board.more_view(name, cursor, _count(above))
    headers = {}
    if "HX-Current-URL" in request.headers:
        headers["HX-Replace-Url"] = f"/board?{urlencode({**shown_counts(request), name: page['shown']})}"
    template = "partials/board_archived.html" if name == "archived" else "partials/board_page.html"
    return templates.TemplateResponse(request, template, {
        **page, "more_page": True,
        # The button is gone: focus goes to the first card it brought.
        "focus_card": page["cards"][0]["id"] if page["cards"] else None,
    }, headers=headers)


@router.get("/board/cards/{card_id}")
def board_card(request: Request, card_id: int):
    return render_card_detail(request, card_id)


@router.get("/board/cards/{card_id}/edit")
def board_card_edit(request: Request, card_id: int):
    try:
        card = board.get_card(card_id, with_comments=False)
    except board.CardNotFound:
        return render_card_gone(request)
    return templates.TemplateResponse(request, "partials/board_card_form.html", {"card": card, **form_context()})
