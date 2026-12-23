"""The Board tab's actions on a card (post, edit, move, assign, comment,
archive, delete) and the operator's sign-in and sign-out."""
import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.routers._shared import _form_error

router = APIRouter(prefix="/actions")
logger = logging.getLogger(__name__)

# The Board tab's actions (services/board.py). One from the columns answers
# with the columns (view=board); one from a card's dialog with the dialog,
# and the columns behind it reload (view=detail). Who a card is from or for
# is a form field, never ?agent= (main.mirrors_are_read_only).

def _board_fields(title, from_agent, for_agent, priority, done_md, next_md, repo, branch, pr_url,
                  project_slug, session_id, session_agent) -> dict:
    return {
        "title": title, "from_agent": from_agent, "for_agent": for_agent, "priority": priority,
        "done_md": done_md, "next_md": next_md, "repo": repo, "branch": branch, "pr_url": pr_url,
        "project_slug": project_slug, "session_id": session_id, "session_agent": session_agent,
    }


@router.post("/board/cards")
def board_card_create(
    request: Request, title: str = Form(""), from_agent: str = Form(""), for_agent: str = Form(""),
    priority: str = Form(""), done_md: str = Form(""), next_md: str = Form(""), repo: str = Form(""),
    branch: str = Form(""), pr_url: str = Form(""), project_slug: str = Form(""),
    session_id: str = Form(""), session_agent: str = Form(""), create_key: str = Form(""),
):
    from app.routers.partials_board import render_board
    from app.services import board

    fields = _board_fields(title, from_agent or board.YOU, for_agent, priority, done_md, next_md, repo,
                           branch, pr_url, project_slug, session_id, session_agent)
    try:
        # The form's key: sent again (Post card after an answer that looked
        # like an error), it gets the card it posted, even with From changed
        # since. A form from before the key has none, and posts as it did.
        card = board.create_card(**fields, form_key=create_key)
    except ValueError as e:
        # The New card dialog stays open with what was typed.
        return _form_error(request, str(e))
    note = board.record_note(f"Posted “{card['title']}”.")
    try:
        # The form comes back empty and closed, with a new key (fresh_head);
        # focus goes to the card.
        return render_board(request, note=note, announce=True, focus_card=card["id"], fresh_head=True)
    except Exception:
        # The card is posted: an answer that failed to draw said it wasn't,
        # and was posted again. The page reloads instead, and the board says
        # "Posted" once it can be drawn (board.recent_note).
        logger.exception("Posted card %s, but couldn't draw the board", card["id"])
        return Response(headers={"HX-Refresh": "true"})


BOARD_EDIT_STALE = ("This card was changed after you opened it, so nothing was saved. "
                    "Copy what you want to keep, then load the latest version.")
BOARD_EDIT_OLD_FORM = ("This form is from before the dashboard was updated, so nothing was saved. "
                       "Copy what you want to keep, then reopen the card.")


def _board_edit_refused(request: Request, card_id: int, message: str):
    """An Edit that would put back what was changed since it was opened: said
    in the form, which keeps what was typed, with a button that loads the card
    as it is now. The draft goes only if the user takes it."""
    return _form_error(request, message, "partials/board_card_stale.html", card_id=card_id)


@router.post("/board/cards/{card_id}/update")
def board_card_update(
    request: Request, card_id: int, title: str = Form(""), from_agent: str = Form(""),
    for_agent: str = Form(""), priority: str = Form(""), done_md: str = Form(""), next_md: str = Form(""),
    repo: str = Form(""), branch: str = Form(""), pr_url: str = Form(""), project_slug: str = Form(""),
    session_id: str = Form(""), session_agent: str = Form(""), revision: str = Form(""),
):
    from app.routers.partials_board import render_card_detail, render_card_gone
    from app.services import board

    fields = _board_fields(title, from_agent, for_agent, priority, done_md, next_md, repo, branch, pr_url,
                           project_slug, session_id, session_agent)
    try:
        # The revision the form was opened at. A form opened before there were
        # revisions has none: saved blind, it could put back newer work.
        opened_at = int(revision)
    except ValueError:
        return _board_edit_refused(request, card_id, BOARD_EDIT_OLD_FORM)
    try:
        board.update_card(card_id, fields, revision=opened_at)
    except board.CardNotFound:
        return render_card_gone(request)
    except board.CardChanged:
        return _board_edit_refused(request, card_id, BOARD_EDIT_STALE)
    except ValueError as e:
        return _form_error(request, str(e))
    return render_card_detail(request, card_id, changed=True, focus="edit")


@router.post("/board/cards/{card_id}/move")
def board_card_move(request: Request, card_id: int, status: str = Form(""), view: str = Form("board")):
    from app.routers.partials_board import render_board, render_card_detail, render_card_gone
    from app.services import board

    try:
        card = board.move_card(card_id, status)
    except board.CardNotFound:
        return render_card_gone(request)
    except ValueError as e:
        return render_board(request, note=board.record_note(str(e), ok=False), announce=True, focus_note=True,
                            retarget=True)
    if view == "detail":
        return render_card_detail(request, card_id, changed=True, focus="move")
    note = board.record_note(f"Moved “{card['title']}” to {board.STATUS_LABELS[card['status']]}.")
    return render_board(request, note=note, announce=True, focus_card=card["id"])


@router.post("/board/cards/{card_id}/assign")
def board_card_assign(request: Request, card_id: int, for_agent: str = Form("")):
    from app.routers.partials_board import render_card_detail, render_card_gone
    from app.services import board

    try:
        board.assign_card(card_id, for_agent)
    except board.CardNotFound:
        return render_card_gone(request)
    except ValueError as e:
        return _form_error(request, str(e))
    return render_card_detail(request, card_id, changed=True, focus="assign")


@router.post("/board/cards/{card_id}/comments")
def board_card_comment(request: Request, card_id: int, body: str = Form("")):
    from app.routers.partials_board import render_card_detail, render_card_gone
    from app.services import board

    try:
        board.add_comment(card_id, board.YOU, body)
    except board.CardNotFound:
        return render_card_gone(request)
    except ValueError as e:
        # `required` lets a blank comment through: said in the form, which
        # keeps what was typed.
        return _form_error(request, str(e))
    return render_card_detail(request, card_id, changed=True, focus="comment")


def _board_card_archived(request: Request, card_id: int, archived: bool):
    from app.routers.partials_board import render_board, render_card_gone
    from app.services import board

    try:
        card = board.set_archived(card_id, archived)
    except board.CardNotFound:
        return render_card_gone(request)
    verb = "Archived" if archived else "Put back on the board:"
    # The card's dialog (if it was open) closes; focus goes to the note, or
    # to the card where it is back in its column.
    return render_board(request, note=board.record_note(f"{verb} “{card['title']}”."), announce=True,
                        focus_note=archived, focus_card=None if archived else card["id"],
                        close_modal=True, archive_changed=True)


@router.post("/board/cards/{card_id}/archive")
def board_card_archive(request: Request, card_id: int):
    return _board_card_archived(request, card_id, True)


@router.post("/board/cards/{card_id}/unarchive")
def board_card_unarchive(request: Request, card_id: int):
    return _board_card_archived(request, card_id, False)


@router.post("/board/cards/{card_id}/delete")
def board_card_delete(request: Request, card_id: int):
    from app import board_tokens
    from app.main import from_own_page, operator_sent  # main imports this module
    from app.routers.partials_board import render_board, render_card_gone
    from app.services import board

    # For good, so the operator's only. With Board tokens on, signed in on
    # the page or with the operator's token, as every Board action is
    # (main.board_actions_are_the_pages); off, from the Board page: an
    # agent's script, which sends no Sec-Fetch-Site or Origin, can't.
    allowed = operator_sent(request.headers) if board_tokens.enabled() else from_own_page(request.headers)
    if not allowed:
        logger.warning("Refused to delete Board card %s: no page of the dashboard sent it", card_id)
        return Response("Refused: a card is deleted on the Board page only.", status_code=403, media_type="text/plain")
    try:
        title = board.delete_card(card_id)
    except board.CardNotFound:
        return render_card_gone(request)
    return render_board(request, note=board.record_note(f"Deleted “{title}”."), announce=True, focus_note=True,
                        close_modal=True, archive_changed=True)


# The operator's sign-in on the Board page (partials/board_operator.html),
# with Board tokens on: main.board_actions_are_the_pages lets both through,
# since the token sent proves the one and the other only ends the session it
# is sent with. The cross-site guard still applies to both. The cookie is
# HttpOnly and SameSite=Strict; Secure only over https, since the dashboard is
# served over plain http on its tailnet address, where a Secure cookie is
# never sent back (the tailnet's own encryption carries it).
# Both forms also post without htmx (it didn't load): then the answer sends
# the browser back to the Board (303), whose address never holds the token.


def _operator_cookie(request: Request) -> dict:
    from app import board_tokens

    return {"key": board_tokens.SESSION_COOKIE, "path": "/", "httponly": True, "samesite": "strict",
            "secure": request.url.scheme == "https"}


def _sign_in_refused(request: Request, why: str):
    """A refused sign-in, said in the form, which keeps what was typed. Posted
    without htmx, the browser goes back to the Board, whose box says it
    (partials_board.operator_context): the address carries `why`, a word of
    SIGN_IN_REFUSALS, the same whatever was typed."""
    from app.routers.partials_board import SIGN_IN_REFUSALS

    if request.headers.get("HX-Request"):
        return _form_error(request, SIGN_IN_REFUSALS[why])
    return RedirectResponse(f"/board?sign-in={why}", status_code=303)


@router.post("/board/sign-in")
def board_sign_in(request: Request, token: str = Form("")):
    from app import board_tokens
    from app.routers.partials_board import render_operator

    try:
        session = board_tokens.sign_in(token)
    except board_tokens.NoToken:
        # Never the token: not even part of it.
        logger.warning("Refused an operator sign-in on the Board page: not the operator's token")
        return _sign_in_refused(request, "not-operator")
    except board_tokens.Unusable:
        return _sign_in_refused(request, "unusable")
    except OSError:
        logger.exception("Couldn't sign the operator in on the Board page: the dashboard's key can't be read")
        return _sign_in_refused(request, "no-key")
    if request.headers.get("HX-Request"):
        response = render_operator(request, signed_in=True)
    else:
        response = RedirectResponse("/board", status_code=303)
    response.set_cookie(value=session, max_age=board_tokens.SESSION_S, **_operator_cookie(request))
    return response


@router.post("/board/sign-out")
def board_sign_out(request: Request):
    from app.routers.partials_board import render_operator

    if request.headers.get("HX-Request"):
        response = render_operator(request, signed_in=False)
    else:
        response = RedirectResponse("/board", status_code=303)
    response.delete_cookie(**_operator_cookie(request))
    return response
