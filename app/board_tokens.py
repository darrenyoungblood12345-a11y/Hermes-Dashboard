"""Who may call the Board's API (deploy/BOARD_API.md, "Board tokens").

Off unless the owner lists tokens in board_tokens.json in the dashboard's
data folder: without the file, or with an empty list, the API is open to
anything on the tailnet as it always was, and the agents that call it with
no token go on working. With tokens listed, every call carries one
(Authorization: Bearer …), and an agent's token acts under that agent's id
only; the operator's acts under any. A file that is there but can't be used
refuses every call rather than turning the check off without a word.

A token is compared in constant time, and never logged or put in an answer.

The operator signs in on the Board page with the operator's token (a
browser can't send one with the page's own requests): sign_in answers with
a session cookie's value, an expiry and a nonce signed with the dashboard's
key (chat_files.sign_text, the download links' key) over the digest of the
token it was bought with. It holds neither the token nor its digest, only a
signature nothing gives them back from. The key outlives a restart, so a
session does too, for SESSION_S; signing out ends it in that browser, and
changing the operator's token in the file ends every one at once.
"""
import hashlib
import json
import logging
import re
import secrets
import time
from pathlib import Path

from app.agents import AGENT_ID
from app.config import DASHBOARD_DATA_DIR
from app.services import chat_files

logger = logging.getLogger(__name__)

TOKENS_FILE = DASHBOARD_DATA_DIR / "board_tokens.json"
# Who a token is the operator's: any name goes. No agent id can be "*".
OPERATOR = "*"
TOKEN_CHARS = 24
# RFC 6750's token characters, long enough not to be guessed:
# `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` makes one.
TOKEN = re.compile(rf"[A-Za-z0-9._~+/=-]{{{TOKEN_CHARS},512}}")
NO_TOKEN = "Send a Board token the dashboard knows: Authorization: Bearer <token>."
NOT_OPERATOR = "That isn't the operator's Board token."
UNUSABLE = ("The Board's tokens file (board_tokens.json in the dashboard's data folder) can't be used: "
            "fix it or remove it. The dashboard's log says what is wrong.")

# The operator's session on the Board page: the cookie, how long it lasts
# (a working day: then the token is asked for again), what its signature is
# for (signed with the rest, so it is never valid for another use), and its
# shape: expiry.nonce.signature.
SESSION_COOKIE = "board_operator"
SESSION_S = 12 * 3600
SESSION_PURPOSE = "board-operator-session"
SESSION = re.compile(r"(\d{1,12})\.([A-Za-z0-9_-]{22})\.([0-9a-f]{64})")

# (file, mtime_ns, size) it was read at; the tokens, by digest, to whose they
# are; why it can't be used ("" when it can).
_loaded: tuple = (None, {}, "")


class Unusable(RuntimeError):
    """board_tokens.json is there but can't be used: no call goes through."""


class NoToken(RuntimeError):
    """A call with no token, or one the file doesn't list: the same to the caller."""


def _digest(token: str) -> bytes:
    # Compared as digests, all one length: the comparison takes as long whatever was sent.
    return hashlib.sha256(token.encode()).digest()


def _owner(entry: dict) -> str:
    """Whose an entry's token is: an agent's id, OPERATOR, or '' for neither (or both)."""
    agent = entry.get("agent")
    if entry.get("operator") is True:
        return OPERATOR if agent is None else ""
    return agent if isinstance(agent, str) and AGENT_ID.fullmatch(agent) else ""


def _read(path: Path) -> tuple[dict[bytes, str], str]:
    """The tokens the file lists and '', or {} and why it can't be used. The
    why never quotes the file: what it would quote might be a token."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except OSError as error:
        return {}, f"it can't be read: {error.strerror or type(error).__name__}"
    except (ValueError, RecursionError):
        return {}, "it isn't JSON"
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
        return {}, 'it isn\'t an object with a "tokens" list'
    tokens = {}
    for number, entry in enumerate(data["tokens"], start=1):
        token = entry.get("token") if isinstance(entry, dict) else None
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return {}, f"entry {number} has no token of {TOKEN_CHARS} to 512 letters, digits and -._~+/="
        owner = _owner(entry)
        if not owner:
            return {}, f'entry {number} names neither an agent id ("agent") nor the operator ("operator": true)'
        digest = _digest(token)
        if digest in tokens:
            return {}, f"entry {number} lists a token an entry before it has"
        tokens[digest] = owner
    return tokens, ""


def _tokens() -> dict[bytes, str]:
    """The tokens listed ({}: tokens are off), read again whenever the file
    changes: a stat per call. Raises Unusable."""
    global _loaded
    try:
        stat = TOKENS_FILE.stat()
        key = (str(TOKENS_FILE), stat.st_mtime_ns, stat.st_size)
    except OSError as error:
        key = (str(TOKENS_FILE), type(error).__name__, None)
    if _loaded[0] != key:
        tokens, why = _read(TOKENS_FILE)
        if why:
            logger.warning("%s can't be used (%s): the Board's API refuses every call until it is fixed or removed",
                           TOKENS_FILE, why)
        _loaded = (key, tokens, why)
    if _loaded[2]:
        raise Unusable(UNUSABLE)
    return _loaded[1]


def _whose(sent: bytes, tokens: dict[bytes, str]) -> str:
    """Whose the token with digest `sent` is, or '' for no one's. Every
    listed token is compared, whichever one matches: the time taken says
    nothing about which, or whether one did."""
    found = ""
    for listed, owner in tokens.items():
        if secrets.compare_digest(sent, listed):
            found = owner
    return found


def enabled() -> bool:
    """Whether a call needs a token: tokens are listed, or the file can't be used."""
    try:
        return bool(_tokens())
    except Unusable:
        return True


def holder(authorization: str | None) -> str | None:
    """Whose token a call's Authorization header carries: an agent's id or
    OPERATOR; None with tokens off (anyone may call, under any name). Raises
    NoToken for no token or one the file doesn't list, Unusable when it
    can't be used."""
    tokens = _tokens()
    if not tokens:
        return None
    scheme, _, sent = (authorization or "").strip().partition(" ")
    found = _whose(_digest(sent.strip() if scheme.lower() == "bearer" else ""), tokens)
    if not found:
        raise NoToken(NO_TOKEN)
    return found


def is_operator(authorization: str | None) -> bool:
    """Whether a call carries the operator's token: never with tokens off,
    or with a file that can't be used."""
    try:
        return holder(authorization) == OPERATOR
    except (NoToken, Unusable):
        return False


def _session_signature(expires: str, nonce: str, operator: bytes) -> str:
    """The signature of a session bought with the operator token whose digest
    is `operator`. OSError when the key can't be read or made."""
    return chat_files.sign_text(SESSION_PURPOSE, expires, nonce, operator.hex())


def sign_in(token: str) -> str:
    """A new operator session's cookie value, for the operator's token sent on
    the page. Any other (an agent's, one the file doesn't list, none) raises
    NoToken(NOT_OPERATOR), alike and in the same time; Unusable as holder
    does; OSError when the key can't be read or made."""
    sent = _digest(str(token or "").strip())
    if _whose(sent, _tokens()) != OPERATOR:
        raise NoToken(NOT_OPERATOR)
    expires, nonce = str(int(time.time()) + SESSION_S), secrets.token_urlsafe(16)
    return f"{expires}.{nonce}.{_session_signature(expires, nonce, sent)}"


def is_operator_session(cookie: str | None) -> bool:
    """Whether `cookie` is a session sign_in gave, not yet over, bought with
    an operator token the file lists now: never with tokens off, or with a
    file that can't be used. One that ends later than a session can last
    (the clock was put back) is over too."""
    match = SESSION.fullmatch(cookie or "")
    if not match:
        return False
    expires, nonce, signature = match.groups()
    now = time.time()
    if not now < int(expires) <= now + SESSION_S:
        return False
    try:
        operators = [listed for listed, owner in _tokens().items() if owner == OPERATOR]
        # Each operator token is tried, whichever one the session was bought with.
        return any([chat_files.verify_text(signature, SESSION_PURPOSE, expires, nonce, listed.hex())
                    for listed in operators])
    except Unusable:
        return False
    except OSError as error:
        logger.warning("Couldn't check an operator session on the Board page: %s", error)
        return False
