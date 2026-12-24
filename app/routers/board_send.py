"""A Board card's Send step (services/card_send.py): in the card's dialog,
"Send to agent…" opens a form where the user picks an agent, sees whether it
can be reached, may add a message and sends; the card and its context then
start work on that agent at once, and a short Sent view says so.

Who is sending is the request's TCP peer (send_targets.peer_of), worked out
again in every route here and never read from a field or the address: the
Claude Code and Codex rows are those of the device whose browser asks.

While an earlier send of the card may have started (its row is 'unknown'),
the step offers no new send: it says where that send went and when, and
offers Check again (card_send.check_send, which asks that agent and starts
nothing) and It didn't start (board.drop_send), and, for Hermes here, It
started (check_send, on the user's word).
"""
import logging
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from app import agents, board_tokens, send_targets
from app.deps import templates
from app.routers import actions
from app.routers.partials_board import operator_context, render_card_detail, render_card_gone
from app.services import agent_sync, board, card_send, send_transport
from app.services.sessions_stats import humanize_ago

router = APIRouter()
logger = logging.getLogger(__name__)

SEND_REFUSED = "Refused: a card is sent from the Board page only."
# A path on this dashboard, and nothing a browser could read as another
# host's address: no second slash or backslash after the first, and no space or
# control character (a browser drops a tab or a newline from an address).
_DASHBOARD_PATH = re.compile(r"/(?![/\\])[^\s\x00-\x1f\x7f]*")


def _agent_name(kind: str, label: str, place: str) -> str:
    """How the Send step and the Sent view name an agent: "Hermes on the
    server", "Claude Code on Laptop 1", or a tool by its name alone when no
    device of this one's is set up for it."""
    who = "Hermes" if kind in ("hermes-local", "hermes-ssh") else label
    return f"{who} on {place}" if place else who


def _row(target: send_targets.SendTarget) -> dict:
    """A target as the form lists it. A remote one that can be sent to shows
    its last check while that is fresh (cached_reach, which never blocks);
    without one, its chip asks for a check by itself. A mirror's row says how
    recent its copy is, in the Sync card's words."""
    remote = target.kind != "hermes-local"
    return {
        "id": target.id, "label": target.label, "place": target.place, "kind": target.kind,
        "available": target.available, "why_not": target.why_not,
        "name": _agent_name(target.kind, target.label, target.place),
        "last_known": agent_sync.sync_status(target.agent) if target.kind == "hermes-ssh" else None,
        "reach": send_transport.cached_reach(target) if remote and target.available else None,
    }


def _preview(card_id: int, target_id: str, peer: str, base_url: str) -> str:
    """The prompt as the picked agent would get it, or "" when it can't be
    made: the form still opens, without it."""
    try:
        return card_send.preview(card_id=card_id, target_id=target_id, peer=peer, base_url=base_url)
    except Exception:
        logger.exception("Couldn't show what a send of Board card %s would say", card_id)
        return ""


def _revision(value: str) -> int | None:
    """The revision the form was opened at; None when it sent no number."""
    value = value.strip()
    return int(value) if value.isascii() and value.isdecimal() and len(value) <= 18 else None


def _dashboard_link(link: str) -> str:
    """A link the Sent view may show: a page of this dashboard only."""
    return link if _DASHBOARD_PATH.fullmatch(link) else ""


@router.get("/partials/board/cards/{card_id}/send")
def board_card_send(request: Request, card_id: int):
    return _send_step(request, card_id)


def _send_step(request: Request, card_id: int, notice: str = "", target_id: str = "", note: str = ""):
    """The card's Send step; *notice*, a line said above its form (Check
    again found the earlier send never started, or the card changed while
    the form was open: then *target_id* and *note* are what the user had
    picked and typed in it)."""
    peer = send_targets.peer_of(request)
    try:
        card = board.present(board.get_card(card_id), detail=True)
    except board.CardNotFound:
        return render_card_gone(request)
    if card["archived"]:
        # An archived card is sent nowhere: its dialog, which has no Send.
        return render_card_detail(request, card_id)
    send = board.send_of(card_id)
    if send is not None and not card_send.on_its_way(send):
        return _render_unknown(request, card, send, peer)
    listed = send_targets.targets(peer)
    rows = [_row(target) for target in listed]
    selected = send_targets.default_target_id(card, peer)
    if any(row["id"] == target_id and row["available"] for row in rows):
        selected = target_id
    return templates.TemplateResponse(request, "partials/board_card_send.html", {
        "card": card,
        "targets": rows,
        "selected": selected,
        "selected_name": next((row["name"] for row in rows if row["id"] == selected), ""),
        "send_key": card_send.new_send_key(),
        "revision": card["revision"],
        # Where the card stands, as the form shows it: one that moved, changed hands or was commented on is refused.
        "seen": board.seen_state(card),
        # What each choice resolves to now: a send to one that changed meanwhile is refused.
        "offered": card_send.offered(listed),
        "preview": _preview(card_id, selected, peer, str(request.base_url)),
        "note": note,
        "note_chars": card_send.NOTE_CHARS,
        "operator_needed": _operator_needed(request),
        "notice": notice,
    })


def _operator_needed(request: Request) -> bool:
    operator = operator_context(request)["operator"]
    return operator["on"] and not operator["signed_in"]


def _render_unknown(request: Request, card: dict, send: dict, peer: str):
    """The step while an earlier send of the card may have started, or did
    and the card couldn't be marked: no new send, but who it went to and
    when, and Check again (when this device can ask that very agent) and It
    didn't start. Hermes here isn't asked (`here`): Check again marks the
    card sent, which couldn't be updated then (`taken`), or, when the
    dashboard or the chat stopped before Hermes answered, looks for the card in Hermes's
    history of that chat (`chat`, its link). The user can say It started
    then too."""
    here = send["target_id"] == agents.local_agent().id
    return templates.TemplateResponse(request, "partials/board_card_send_unknown.html", {
        "card": card,
        "who": card_send.sent_to(send),
        "ago": humanize_ago(send["created_at"]),
        "detail": card_send.why_unknown(send),
        "send_key": send["send_key"],
        "why_not": card_send.why_not_checked(send, peer),
        "here": here,
        "taken": here and card_send.couldnt_be_updated(send),
        "chat": card_send.chat_link(send) if here else "",
        "operator_needed": _operator_needed(request),
    })


@router.get("/partials/board/send-targets/{target_id}/status")
def board_send_status(request: Request, target_id: str):
    """A target's chip in the Send step, after a check. A plain def: a probe
    may take seconds over ssh, and runs in the threadpool. A target this
    device can't send to is never probed: its chip says why."""
    try:
        target = send_targets.get_target(target_id, send_targets.peer_of(request))
    except send_targets.UnknownTarget:
        raise HTTPException(404)
    if target.available:
        reach = send_transport.probe(target)
    else:
        reach = send_transport.Reach(ok=False, text=target.why_not, checked_at=send_transport._now())
    return templates.TemplateResponse(request, "partials/board_send_status.html", {"target": target, "reach": reach})


def _refused(request: Request, card_id: int) -> Response | None:
    """A 403 unless the operator sent it, as Delete is
    (actions.board_card_delete): with Board tokens on, signed in on the page
    or with the operator's token; off, from the Board page, which an agent's
    script (no Sec-Fetch-Site or Origin) is not."""
    from app.main import from_own_page, operator_sent  # main imports this module

    allowed = operator_sent(request.headers) if board_tokens.enabled() else from_own_page(request.headers)
    if allowed:
        return None
    logger.warning("Refused to send Board card %s: no page of the dashboard sent it", card_id)
    return Response(SEND_REFUSED, status_code=403, media_type="text/plain")


@router.post("/actions/board/cards/{card_id}/send")
async def board_card_send_action(request: Request, card_id: int, target: str = Form(""), note: str = Form(""),
                                 send_key: str = Form(""), revision: str = Form(""), offered: str = Form(""),
                                 seen: str = Form("")):
    # It starts an agent, so the operator's only.
    refused = _refused(request, card_id)
    if refused is not None:
        return refused
    if not offered.strip():
        # A form from before its choices were recorded: it can't say what it showed.
        return actions._form_error(request, card_send.BAD_KEY)
    peer = send_targets.peer_of(request)
    try:
        result = await card_send.send_card(card_id=card_id, target_id=target, note=note, send_key=send_key,
                                           revision=_revision(revision), peer=peer,
                                           base_url=str(request.base_url), offered=offered, seen=seen.strip())
    except board.CardNotFound:
        return render_card_gone(request)
    except card_send.SendStale as error:
        # The form shows the card as it no longer is: the step opens afresh, the agent picked and the message kept.
        return _send_step(request, card_id, notice=str(error), target_id=target, note=note)
    except card_send.SendRefused as error:
        # Said in the form's .form-error: the agent picked and the message stay.
        return actions._form_error(request, str(error))
    return _render_answer(request, card_id, result)


@router.post("/actions/board/cards/{card_id}/send/check")
async def board_card_send_check(request: Request, card_id: int, send_key: str = Form("")):
    """Check again: ask the agent an earlier send of the card went to what
    that send did (card_send.check_send), which starts nothing. Started:
    the Sent view. Never started: the card is free, and the Send step opens
    afresh, saying so, for a send the user makes. No answer yet: said in
    the form's .form-error. It marks or frees the card, so the operator's
    only, as Send is."""
    return await _checked(request, card_id, send_key)


@router.post("/actions/board/cards/{card_id}/send/confirm")
async def board_card_send_confirm(request: Request, card_id: int, send_key: str = Form("")):
    """It started: the user, having looked, says that a send to Hermes here
    that may have started did (card_send.check_send's *confirmed*): the
    card is marked sent, and says by whose word. The operator's only."""
    return await _checked(request, card_id, send_key, confirmed=True)


async def _checked(request: Request, card_id: int, send_key: str, confirmed: bool = False) -> Response:
    refused = _refused(request, card_id)
    if refused is not None:
        return refused
    try:
        result = await card_send.check_send(card_id, send_key, send_targets.peer_of(request), confirmed=confirmed)
    except board.CardNotFound:
        return render_card_gone(request)
    except card_send.NeverStarted as error:
        logger.info("Board card %s: its send that may have started never did, its agent says", card_id)
        return _send_step(request, card_id, notice=str(error))
    except card_send.SendRefused as error:
        return actions._form_error(request, str(error))
    return _render_answer(request, card_id, result)


@router.post("/actions/board/cards/{card_id}/send/dismiss")
def board_card_send_dismiss(request: Request, card_id: int, send_key: str = Form("")):
    """It didn't start: the user, having looked, says an earlier send that
    may have started didn't (board.drop_send), and the Send step opens
    afresh. A send an answer ended meanwhile, or one still on its way, is
    left as it is, and the card's dialog says where the card is."""
    refused = _refused(request, card_id)
    if refused is not None:
        return refused
    try:
        send = board.send_of(card_id)
        following = send is not None and card_send.on_its_way(send)
        dropped = not following and board.drop_send(card_id, send_key)
    except board.CardNotFound:
        return render_card_gone(request)
    if not dropped:
        return render_card_detail(request, card_id, changed=True)
    logger.info("Board card %s: the user said its send that may have started didn't", card_id)
    return board_card_send(request, card_id)


def _render_answer(request: Request, card_id: int, result: card_send.SendResult):
    return (_render_pending if result.pending else _render_sent)(request, card_id, result)


def _render_pending(request: Request, card_id: int, result: card_send.SendResult):
    """In place of the form, for a send to Hermes here that Hermes hasn't
    said anything of yet: it is still starting, nothing is marked, and the
    Board shows what came of it (the card sent, or a note that it wasn't)
    once the chat says (card_send._follow_here). The columns don't change."""
    try:
        title = board.get_card(card_id, with_comments=False)["title"]
    except board.CardNotFound:
        title = f"Card {card_id}"
    return templates.TemplateResponse(request, "partials/board_card_send_pending.html", {
        "card": {"id": card_id, "title": title},
        "who": _agent_name(result.kind, result.label, result.place),
    })


def _render_sent(request: Request, card_id: int, result: card_send.SendResult):
    """The Sent view, in place of the form; the columns behind reload. The
    agent is named as the send found it (result.kind), never looked up again."""
    try:
        title = board.get_card(card_id, with_comments=False)["title"]
    except board.CardNotFound:
        # Deleted as it was sent: the agent has it all the same.
        title = f"Card {card_id}"
    return templates.TemplateResponse(request, "partials/board_card_sent.html", {
        "card": {"id": card_id, "title": title},
        "result": result,
        "who": _agent_name(result.kind, result.label, result.place),
        "link": _dashboard_link(result.link),
        "link_text": card_send.link_label(result.link),
    }, headers={"HX-Trigger": "board-changed"})
