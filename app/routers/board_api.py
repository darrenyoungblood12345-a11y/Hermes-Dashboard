"""The Board's API for agents (deploy/BOARD_API.md): post a card, list the
ones to pick up, claim one, comment, mark it done.

JSON in and out. Who is posting or claiming is said in the body or in
for_agent / from_agent, never in ?agent=: a request that names a mirror agent
there is refused before it reaches a route (main.mirrors_are_read_only).
With Board tokens on (app/board_tokens.py), who is calling is the token's,
whatever the body says: a name there must be the token's agent (_acting_as),
and an edit is the card's own agents' only (_editor). Without tokens it is
whatever the caller says. Archiving and deleting are the operator's, on the
page. Who may call what: deploy/BOARD_API.md.
"""
from contextvars import ContextVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app import board_tokens
from app.routers.claude_api import ReportValidationRoute
from app.services import board

# Whose Board token the call carries, for _acting_as: None with tokens off.
# Set by _authenticated, which is async so that it runs in the request's own
# task: a sync route runs in a thread that starts from a copy of its context.
# No default: a route that ran without it fails, rather than take any name.
_caller: ContextVar[str | None] = ContextVar("board_caller")


async def _authenticated(request: Request) -> None:
    """With Board tokens on, a call without a token the file lists is refused
    (401) before its body is read; off, every call goes through as before."""
    try:
        _caller.set(board_tokens.holder(request.headers.get("authorization")))
    except board_tokens.NoToken as error:
        raise HTTPException(401, str(error), headers={"WWW-Authenticate": "Bearer"})
    except board_tokens.Unusable as error:
        raise HTTPException(503, str(error))


def _acting_as(name) -> None:
    """A call acts under its token's agent's id only, or with the operator's
    token under any: 403 for another. A blank name is the board's to refuse (400)."""
    caller, named = _caller.get(), str(name or "").strip().lower()
    if caller in (None, board_tokens.OPERATOR) or not named or named == caller:
        return
    raise HTTPException(403, f"This Board token is {caller}'s: it can't act as {named[:40]!r}.")


def _editor() -> str | None:
    """With tokens on, an agent's token edits only a card it has a part in
    (403 for another, whatever the edit names): the agent board.update_card
    checks the card against, in the edit's own transaction, since a release
    can end its part while the edit is on its way. The operator's token, or
    any call with tokens off, edits any card: None."""
    caller = _caller.get()
    return None if caller == board_tokens.OPERATOR else caller


router = APIRouter(prefix="/api/board", route_class=ReportValidationRoute, dependencies=[Depends(_authenticated)])

CardId = Path(ge=1, le=board.MAX_CARD_ID)
CARD_KEYS = (
    "id", "title", "done_md", "next_md", "from_agent", "for_agent", "status", "claimed_by", "priority",
    "repo", "branch", "pr_url", "project_slug", "session_id", "session_agent",
    "created_at", "updated_at", "claimed_at", "done_at", "archived_at", "comment_count", "revision",
)


class _Body(BaseModel):
    # A mistyped key is refused, not dropped without a word.
    model_config = ConfigDict(extra="forbid")


class NewCard(_Body):
    title: str
    from_agent: str
    for_agent: str = board.ANYONE
    done_md: str = ""
    next_md: str = ""
    priority: str = "normal"
    repo: str = ""
    branch: str = ""
    pr_url: str = ""
    project_slug: str = ""
    session_id: str = ""
    session_agent: str = ""
    # The poster's own key for this post: sent again, it gets the card it
    # posted (board.create_card). Not part of the card.
    create_key: str = ""


class CardChanges(_Body):
    title: str | None = None
    from_agent: str | None = None
    for_agent: str | None = None
    done_md: str | None = None
    next_md: str | None = None
    priority: str | None = None
    repo: str | None = None
    branch: str | None = None
    pr_url: str | None = None
    project_slug: str | None = None
    session_id: str | None = None
    session_agent: str | None = None
    # The card's revision when the agent read it: an edit made since is a
    # 409, not overwritten (board.update_card). Not part of the change.
    revision: int | None = None


class By(_Body):
    by: str
    # What the claim answered with; '' for a claim from before tokens.
    claim_token: str = ""


class Claim(By):
    # The run's own key for this claim: sent again with it, a claim whose
    # answer was lost gets the same claim_token back (board.claim_card).
    # Not part of the card, and in no answer.
    claim_key: str = ""


class Done(_Body):
    by: str
    comment: str = ""
    claim_token: str = ""


class NewComment(_Body):
    author: str
    body: str


def _public(card: dict) -> dict:
    shown = {key: card[key] for key in CARD_KEYS}
    if "comments" in card:
        shown["comments"] = card["comments"]
    return shown


def _answer(work):
    """Run a board call, turning what it refuses into a status an agent can
    act on: 404 the card is gone, 409 it is someone else's or another
    claim's, or for a post may be the one it already made (with the card as it
    stands), 400 the request says something the board can't hold."""
    try:
        return work()
    except board.CardNotFound as error:
        return JSONResponse({"detail": str(error)}, status_code=404)
    except board.ClaimConflict as error:
        return JSONResponse({"detail": str(error), "card": _public(error.card)}, status_code=409)
    except board.NoRoom as error:
        # The board or the disk is full: nothing was changed.
        return JSONResponse({"detail": str(error)}, status_code=507)
    except board.NotParty as error:
        # An agent's edit of a card it has no part in: nothing was changed.
        return JSONResponse({"detail": str(error)}, status_code=403)
    except ValueError as error:
        return JSONResponse({"detail": str(error)}, status_code=400)


def _changed(card: dict) -> dict:
    return {"ok": True, "card": _public(card), "unlisted": board.unlisted(card)}


@router.get("/agents")
def list_agents():
    """The ids a card can be from or for."""
    return {
        "agents": [{"id": person["id"], "label": person["label"], "kind": person["kind"]}
                   for person in board.people()],
        "for_anyone": board.ANYONE,
    }


@router.post("/cards")
def create_card(card: NewCard):
    _acting_as(card.from_agent)
    return _answer(lambda: _changed(board.create_card(**card.model_dump())))


@router.get("/cards")
def list_cards(for_agent: str = "", strict: bool = False, status: str = "", from_agent: str = "",
               archived: bool = False, limit: int = Query(board.LIST_DEFAULT, ge=1, le=board.LIST_MAX),
               cursor: str = ""):
    """`for_agent=mac` lists Mac's cards and anyone's (`strict=true`: only
    Mac's). `status` is one or more of open, claimed, done, comma-separated.
    A page at a time: `next_cursor` is the `cursor` of the next page, null
    after the last."""
    statuses = tuple(name.strip() for name in status.split(",") if name.strip())

    def page():
        cards, next_cursor = board.list_page(
            status=statuses, for_agent=for_agent, strict=strict, from_agent=from_agent,
            archived=archived, limit=limit, cursor=cursor,
        )
        return {"cards": [_public(card) for card in cards], "next_cursor": next_cursor}

    return _answer(page)


@router.get("/cards/{card_id}")
def get_card(card_id: int = CardId):
    return _answer(lambda: {"card": _public(board.get_card(card_id))})


@router.patch("/cards/{card_id}")
def update_card(changes: CardChanges, card_id: int = CardId):
    _acting_as(changes.from_agent)
    named = {key: value or "" for key, value in changes.model_dump(exclude_unset=True, exclude={"revision"}).items()}
    return _answer(lambda: _changed(board.update_card(card_id, named, revision=changes.revision, by=_editor())))


@router.post("/cards/{card_id}/claim")
def claim_card(who: Claim, card_id: int = CardId):
    """The one answer that carries the claim's token: release and done ask for
    it. The same claim sent again with its claim_key carries it again."""
    def claim():
        card, token = board.claim_card(card_id, who.by, token=who.claim_token, key=who.claim_key)
        return {**_changed(card), "claim_token": token}

    _acting_as(who.by)
    return _answer(claim)


@router.post("/cards/{card_id}/release")
def release_card(who: By, card_id: int = CardId):
    _acting_as(who.by)
    return _answer(lambda: _changed(board.release_card(card_id, who.by, token=who.claim_token)))


@router.post("/cards/{card_id}/done")
def complete_card(done: Done, card_id: int = CardId):
    _acting_as(done.by)
    return _answer(lambda: _changed(board.complete_card(card_id, done.by, done.comment, token=done.claim_token)))


@router.post("/cards/{card_id}/comments")
def add_comment(comment: NewComment, card_id: int = CardId):
    _acting_as(comment.author)
    return _answer(lambda: {"ok": True, "comment": board.add_comment(card_id, comment.author, comment.body)})
