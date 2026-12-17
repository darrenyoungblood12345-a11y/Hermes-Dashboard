"""Which links into the chat may send their message by themselves.

/hermes?prefill=<text>&autosend=1 used to start a turn the moment the page
opened, whoever made the link: a page of another site could open a tab on
any prompt and Hermes ran it. Now only the links the dashboard makes do:

- a Daily Overview "Do it" hand-off (daily_actions.chat_handoff_url): its
  daily_action token names a suggestion that is still there and not done,
  the text is that suggestion's prompt, and it names no project (the
  dashboard puts none in a hand-off; chat_send sends none with one either);
- "Chat about this project": the link carries sig=, an HMAC of the text,
  the project and the source with the download links' key
  (chat_files.sign_text), which only this dashboard holds.

/hermes marks its chat form for one of those (data-autosend), and chat.js
sends only then. Any other prefill waits in the box for Send.
"""
import logging
import sqlite3

from starlette.datastructures import ImmutableMultiDict

from app.services import chat_files

logger = logging.getLogger(__name__)

# What the signature is for, signed with the rest: never valid for another use.
PURPOSE = "chat-autosend"
# The parameters the decision reads, each of which a link may carry once:
# chat.js reads the first of a repeated one, this module the last.
LINK_PARAMS = ("prefill", "autosend", "auto", "source", "project", "daily_action", "sig")


def link_signature(text: str, project: str, source: str) -> str:
    """sig= for a link that opens the chat on *project* and sends *text*
    (templates: autosend_sig). "" when the key can't be read or made: the
    link then fills the box and waits for Send, and the card still shows."""
    try:
        return chat_files.sign_text(PURPOSE, text, project, source)
    except OSError as error:
        logger.warning("Couldn't sign a chat link (it won't send by itself): %s", error)
        return ""


def may_autosend(params: ImmutableMultiDict) -> bool:
    """Whether the /hermes address *params* (request.query_params) is a link
    the dashboard made to send its prefill at once."""
    if any(len(params.getlist(name)) > 1 for name in LINK_PARAMS):
        return False
    if "1" not in (params.get("autosend"), params.get("auto")):
        return False
    text = params.get("prefill") or ""
    if not text:
        return False
    try:
        if "daily_action" in params:
            return _handoff_ready(params["daily_action"], text, params.get("project", ""))
        return chat_files.verify_text(
            params.get("sig", ""), PURPOSE, text, params.get("project", ""), params.get("source", ""),
        )
    except (OSError, sqlite3.Error) as error:
        # Nothing to check it by: the text waits in the box for Send.
        logger.warning("Couldn't check a chat link (it won't send by itself): %s", error)
        return False


def _handoff_ready(token: str, text: str, project: str) -> bool:
    """A Daily Overview hand-off of *text* that may go: its token names a
    suggestion as it is now, whose prompt is *text*, and that isn't done.
    It names no *project*: the dashboard never puts one in a hand-off, so
    one there came from whoever made the link, and its context would go to
    Hermes with the prompt."""
    from app.services import daily_actions

    if project:
        return False
    handoff = daily_actions.resolve_handoff(token)
    if handoff is None:
        return False
    _date, _index, suggestion = handoff
    return text == daily_actions.build_chat_prompt(suggestion) and not daily_actions.is_handoff_done(token)
