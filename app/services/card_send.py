"""Sending a Board card to an agent, which starts work on it at once.

The card, its context and the user's message become one prompt
(board.agent_prompt). Hermes on this machine gets it as a new chat; Hermes on
a mirror, Claude Code and Codex get it over ssh (send_transport). If the agent
can't be reached nothing is sent and the card is untouched (SendRefused).
Before the start the card is taken for the send (board.reserve_send), so a
second Send form of the same card is refused while the first is on its way.
After a start the card is marked sent to that agent in one write
(board.mark_sent). A send repeated with its key starts nothing new.

A send that may have started, with no answer to say whether (ssh cut off,
the other machine still starting it or unable to tell), keeps holding the
card as 'unknown' (board.mark_send_unknown): nothing is marked, no other
form may send the card, and only an answer from that agent (the same form
sent again, or Check again: check_send, which asks and never starts
anything) or the user saying it didn't start (board.drop_send), or did
(Hermes here only: check_send's *confirmed*), ends it. A
check that finds the send never started frees the card only once that
machine has closed the send: nothing sent under it starts there after (a
start of it still on its way, or the same form sent again: NeverStarted).

Hermes here has the card once it has said something of the card's turn
(`heard`), or has answered the prompt in a way that doesn't say it never got
it (_taken): not once the chat has a session id, nor once it has sent the
prompt (`prompted`), which Hermes's gateway can still turn down. A chat that
ended with neither (Hermes exited, say) is in doubt (_in_doubt): unless
Hermes's history has the card, its send may have started. A send without that
within SEND_SESSION_WAIT_S is still starting (SendResult.pending), and a task
of its own (_follow_here) marks the card sent once Hermes has it, or frees the
card and says so on the Board once the chat ends without. Hermes goes on with
a prompt it has when the dashboard stops, so the card's row says that it may
have started ('unknown'), and in which chat, from just before the prompt goes
out (_about_to_prompt). Check again then looks for the card in that chat in
Hermes's own history (_in_history).
"""
import asyncio
import hashlib
import logging
import re
import secrets
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, replace
from functools import partial
from urllib.parse import quote

from app import agents, dashboard_db, send_targets
from app.db import StateDbUnavailable, query_state_db
from app.send_targets import SendTarget
from app.services import board, chat_files, send_transport
from app.services.projects import apply_project_chat_context, get_project_chat_context
from app.services.sessions_stats import humanize_ago

logger = logging.getLogger(__name__)

# The message the user may add, in characters.
NOTE_CHARS = 4000
PROMPT_MAX_BYTES = 64_000
# How long a send to Hermes here waits for Hermes to say something of the
# card, before it answers that Hermes is still starting.
SEND_SESSION_WAIT_S = 10.0
SEND_SESSION_POLL_S = 0.05
# Then, how often the send's own task (_follow_here) looks at the chat, and
# renews the card's hold (board.hold_send) while it is still starting.
LOCAL_FOLLOW_POLL_S = 0.5
LOCAL_RENEW_S = 10.0
# How long a send's result answers a repeat of it.
SENT_TTL_S = 600
# A send's key (new_send_key): made with the form, sent with it, so a
# double-click or a retry is the same send.
SEND_KEY = re.compile(r"[A-Za-z0-9_-]{16,64}")
# A run's name on the other machine: card-<id>-<this much of the title>.
NAME_SLUG_CHARS = 40

LONG_NOTE = f"Keep the message under {NOTE_CHARS:,} characters."
STALE = "This card changed after you opened Send: look at it again, then send."
BAD_KEY = "This Send form is out of date: close it and open Send again."
STOPPED = "The send was stopped before it finished: send it again."
ARCHIVED = "Take the card out of the archive first."
CHANGED = "The agents you can send to changed after you opened Send: open Send again."
# Another Send form of the card, sent while this one's is on its way.
HELD = "This card is on its way to {who} (sent {ago}): wait for that send to finish, then look at the card again."
# Another Send form of the card, sent while an earlier send may have started.
MAY_HAVE_STARTED = ("This card may already have started on {who} (sent {ago}): open Send again to check it, "
                    "or to say it didn't start.")
# This form's send may have started on one agent, and it is sent to another.
OTHER_AGENT = "This form's send to {who} may have started: pick {who} and press Send again to check."
# Said after why a send asked again failed, when its first try may have started.
STILL_UNKNOWN = "Whether the first try started there is still not known: press Send again to check."
# A send stopped, or failed in a way nothing explains, once its start was under way.
STOPPED_UNKNOWN = "The send was stopped before {who} answered, so the card may have started there."
FAILED_UNKNOWN = "The send failed before {who} answered, so the card may have started there."
CHECK_AGAIN = "Press Send again on this same form to check."
# Check again (check_send) on a send that an answer or the user ended meanwhile.
NOT_WAITING = "This send isn't waiting for an answer any more: go back to the card to see where it is."
CANT_CHECK = ("{who} can't be asked again from here: the agents you can send to changed, or it runs on another "
              "computer.")
# A start whose card couldn't be marked sent: in the send's answer, and in its row's detail, which says why.
NOT_UPDATED = "It was sent, but the card couldn't be updated"
# The row of a send to Hermes here from just before its chat sends Hermes the card, until the chat says more.
GIVEN_HERE = "Its chat was sending Hermes the card, and no answer of Hermes was written down."
# Which chat that is, at the end of such a row's detail (_chat_here). A row from before 24 December 2026 has none.
CHAT_HERE = " Its chat: {session}"
_CHAT_HERE = re.compile(r" Its chat: (\S+)\Z")
# The same form sent again to Hermes here, whose chat was started: another try would be a second chat.
LOCAL_TAKEN = ("This card was already sent to Hermes here, but it couldn't be updated: open Send again and press Check "
               "again.")
# Where to look for the chat of a send to Hermes here once the send's own answer is forgotten.
LOOK_HERE = "Its chat is under Past sessions if Hermes got the card."
# Check again on a send to Hermes here whose chat Hermes's history doesn't show the card in.
NOT_IN_HISTORY = ("Hermes's history doesn't have the card in that chat, or not yet, so whether Hermes got it is still "
                  "not known.")
NO_HISTORY = "Hermes's history can't be read right now, so whether Hermes got the card is still not known."
NO_CHAT_HERE = "The dashboard didn't write down which chat that was, so it can't look for the card there."
# How the card's comment follows a send to Hermes here that only the user says started (check_send's *confirmed*).
BY_HAND = "Marked sent by hand: no answer of Hermes's says that it got the card."
# Check again found the send never started: the card is free for a Send the user makes.
NEVER_STARTED = ("{who} says that send never started, so nothing of it runs there. Send the card again if you still "
                 "want it to go.")
NOT_FREED = "{who} says that send never started, but the card couldn't be freed: press It didn't start."
# A form whose send Check again found never started, sent again: that machine closed it, and starts nothing of it.
CLOSED = "{who} says this form's send never started, and Check again closed it: open Send again to send the card."
# Said after why Check again got no answer that says what the send did.
CHECK_UNKNOWN = "Whether that send started is still not known."
CHECK_FAILED = "The check failed before {who} answered."
# A send to Hermes here that Hermes hasn't said anything of yet: the card's
# row says so while the prompt hasn't gone out, and so does the answer
# (board_card_send_pending.html).
STILL_STARTING = "Hermes is still starting its chat for it."
# A chat here that ended without Hermes getting the prompt.
NOT_STARTED = "Hermes couldn't start a chat for it: {error}"
STOPPED_HERE = "Hermes's chat for it was stopped before Hermes took the card: send it again."
# What a chat here says that the dashboard stopped itself, so that Hermes got no card the Board doesn't show as sent.
NOT_WRITTEN_HERE = ("The dashboard stopped this run before Hermes got the card: it couldn't write down on the Board that "
                    "the card was going out. Send the card again from the Board.")
NOT_HELD_HERE = ("The dashboard stopped this run before Hermes got the card: the card was deleted, or sent again, while "
                 "this chat was starting. Look on the Board before you send it once more.")
GONE_HERE = "Hermes's chat for it ended without saying it took the card: send it again."
# A chat here that sent Hermes the prompt and ended with no answer of Hermes's to it (_in_doubt).
IN_DOUBT_HERE = "Hermes's chat for it ended before Hermes said anything, so whether Hermes got the card isn't known"
OPEN_AGAIN = "Open Send again to check it, or to say what happened."
# A chat here that sent Hermes the prompt and then failed, in a way that doesn't say Hermes never got it.
FAILED_HERE = "Hermes may have got the card, but its chat ended with an error: {error}"
# The failures of a prompt (chat.turn_failure's codes, and a prompt chat couldn't write to Hermes: not_sent)
# that say nothing of it was run: it never reached Hermes, or Hermes's gateway turned it down.
NEVER_DELIVERED = frozenset({
    "not_sent", "gateway_unavailable", "profile_mismatch", "acp_policy_unavailable", "acp_mcp_policy_unavailable",
    "acp_content_invalid", "not_found", "session_read_only", "permission_denied", "session_busy",
    "revision_conflict", "stale_generation", "invalid_params", "execution_not_ready", "not_ready",
})
# Where Claude Code or Codex runs when its device names no place.
THIS_DEVICE = "the computer you sent from"

# (card_id, send_key) -> (expires, SendResult | asyncio.Future)
_sent: dict = {}


@dataclass(frozen=True)
class SendResult:
    card_id: int
    target_id: str
    label: str
    place: str
    ref: str = ""
    link: str = ""
    follow: str = ""
    warning: str = ""
    kind: str = ""  # the target's (send_targets.KINDS), as it was when it was sent
    # Hermes here hasn't said anything of it yet: nothing is marked, and the
    # card stays held until its chat says more (_follow_here).
    pending: bool = False
    # The other machine answered with what an earlier start of this same send
    # started: the agent got that start's message, not this one's.
    again: bool = False
    # It started, but the card couldn't be marked sent: its row is 'unknown',
    # so Check again marks it (check_send; an agent on another machine is
    # asked first).
    unmarked: bool = False


class SendRefused(ValueError):
    """Nothing was started and the card is untouched: str(error) is the
    sentence the form shows. `unreachable`: the agent couldn't be reached."""

    def __init__(self, message: str, *, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


class SendStale(SendRefused):
    """The card isn't as the form showed it any more (STALE): it was edited,
    moved, claimed, released or commented on. The Send step opens afresh."""

    def __init__(self):
        super().__init__(STALE)


class SendMayHaveStarted(SendRefused):
    """The card may have started on the agent, and nothing said whether: it
    isn't marked sent, and its send's row stays as 'unknown'
    (board.mark_send_unknown), holding the card. str(error) says why; the
    same form sent again asks the same agent what that send did."""


class NeverStarted(SendRefused):
    """Check again (check_send) found that the send never started: the
    agent's machine says so, and has closed that send, so nothing of it
    starts there after; its row is ended (board.drop_send) and the card is
    free, for a Send the user makes. Also a send whose form's send that
    machine closed so (_start): it starts nothing, and its row ends too. And
    a send to Hermes here whose chat ended without Hermes getting the card
    (_sent_here). Nothing was sent; str(error) says so."""


def new_send_key() -> str:
    return secrets.token_urlsafe(18)


def valid_send_key(key) -> bool:
    return isinstance(key, str) and SEND_KEY.fullmatch(key) is not None


# ---------- the prompt ----------

def _note(note) -> str:
    """The user's message as it is sent and kept in the card's comment:
    without the control characters a card never holds, and stripped."""
    try:
        return board._markdown(note, NOTE_CHARS, "The message")
    except ValueError:
        raise SendRefused(LONG_NOTE) from None


def offered(targets) -> str:
    """What the Send form records of the choices it offers: "id:fingerprint"
    for each (send_targets.fingerprint), sent back with the form."""
    return " ".join(f"{target.id}:{send_targets.fingerprint(target)}" for target in targets)


def _shown(offered_field, target_id: str) -> str:
    """The fingerprint the form recorded for *target_id*, "" for none."""
    pairs = offered_field.split() if isinstance(offered_field, str) else []
    return next((fp for shown, _, fp in (pair.partition(":") for pair in pairs) if shown == target_id), "")


def _target(target_id, peer: str) -> SendTarget:
    try:
        return send_targets.get_target(target_id, peer)
    except send_targets.UnknownTarget as error:
        raise SendRefused(str(error)) from None


def _prompt(card: dict, target: SendTarget, base_url: str, note: str) -> str:
    # The address agents elsewhere reach the Board at, when one is set:
    # the one the browser used may be a name only it knows.
    return board.agent_prompt(card, send_targets.board_url() or base_url, target.board_id, note=note,
                              max_bytes=PROMPT_MAX_BYTES)


def preview(card_id: int, target_id: str, peer: str, base_url: str, note: str = "") -> str:
    """The prompt, as it would be sent."""
    card = board.get_card(card_id)
    return _prompt(card, _target(target_id, peer), base_url, _note(note))


def _named(target: SendTarget) -> tuple[str, str]:
    """(label, place): what a send's result and the card's comment call the
    agent and where it runs."""
    if target.kind in ("hermes-local", "hermes-ssh"):
        return "Hermes", target.agent.place
    return target.label, target.place or THIS_DEVICE


def longest_send_s(target: SendTarget) -> float:
    """The longest a send to *target* can hold its card (board.reserve_send):
    its start, then the card's write. A start here waits SEND_SESSION_WAIT_S
    for its chat, and one still starting then renews its hold every
    LOCAL_RENEW_S for this long again while its chat lives (_follow_here);
    one over ssh gives each of the target's hosts, tried one after another,
    send_transport.START_DEADLINE_S; marking the card sent waits
    dashboard_db.WRITE_TIMEOUT_S for the store. A card held longer was left
    so by a dashboard that stopped mid-send: another send may take it if it
    went to Hermes here (whose chat hadn't sent Hermes the card, or the row
    would say so: _about_to_prompt), and it may have started if it went
    elsewhere.
    Not one number: a target has as many hosts as agents.json lists."""
    if target.kind == "hermes-local":
        start = SEND_SESSION_WAIT_S
    else:
        start = send_transport.START_DEADLINE_S * max(1, len(target.remote.hosts))
    return start + dashboard_db.WRITE_TIMEOUT_S


def sent_to(send: dict) -> str:
    """Who a send's row (board.reserve_send) went to: "Hermes on the laptop"."""
    return f"{send['label']} on {send['place']}"


def on_its_way(send: dict) -> bool:
    """Whether the card's send (its row, board.send_of) is still on its way,
    rather than one that may have started and that nothing here follows any
    more. The row of one to Hermes here says 'unknown' before Hermes has
    answered (_about_to_prompt), which is for a dashboard that stops: while
    this one follows its chat, the chat will say what came of it."""
    if send["state"] != "unknown":
        return True
    _, answer = _sent.get((send["card_id"], send["send_key"]), (0, None))
    return send["target_id"] == agents.local_agent().id and (
        isinstance(answer, asyncio.Future) or answer is not None and answer.pending)


def couldnt_be_updated(send: dict) -> bool:
    """Whether a send's row is 'unknown' because the card couldn't be marked
    once the agent had started (_marked), not for want of an answer."""
    return send["detail"].startswith(NOT_UPDATED)


def _held(send: dict, send_key: str) -> str:
    """Why a send was refused while the card is held for another one, or for
    this form's own, to another agent, that may have started: that agent can
    be asked from this form, unless it is Hermes here."""
    if send["send_key"] == send_key:
        here = send["target_id"] == agents.local_agent().id
        return _may_have_started(send) if here else OTHER_AGENT.format(who=sent_to(send))
    if on_its_way(send):
        return HELD.format(who=sent_to(send), ago=humanize_ago(send["updated_at"]))
    return _may_have_started(send)


def _may_have_started(send: dict) -> str:
    return MAY_HAVE_STARTED.format(who=sent_to(send), ago=humanize_ago(send["created_at"]))


def _reserve(card: dict, target: SendTarget, revision: int, send_key: str, note: str, seen: str) -> None:
    """Take the card for this send (board.reserve_send), or SendRefused."""
    label, place = _named(target)
    try:
        board.reserve_send(card["id"], revision, send_key, target_id=target.id, label=label, place=place,
                           held_for=longest_send_s(target), target_fp=send_targets.fingerprint(target), note=note,
                           seen=seen)
    except board.CardChanged:
        raise SendStale() from None
    except board.SendHeld as held:
        raise SendRefused(_held(held.send, send_key)) from None
    except ValueError as error:  # archived meanwhile
        raise SendRefused(str(error)) from None


def _prepared(card_id: int, target_id: str, note: str, revision, peer: str, base_url: str,
              send_key: str, offered_field: str, seen: str = "") -> tuple[dict, SendTarget, str, str, bool, str | None]:
    """The card, the target, the message and the prompt of a send that may
    go ahead, with the card taken for it (_reserve, last: a send refused
    takes nothing), whether it is a retry: the same form's send held it
    before this try and may have started (board.may_have_started), and the
    message its row had for that agent before this try ('' for none, or for
    two that differed; None when there was no such row, or it kept no
    message). SendRefused says why one can't go. The target is the one the
    form offered (`offered_field`), resolved once: the start, the card's row
    and the result all use it. `seen`, where the card stood then
    (board.seen_state): checked unless this form's own send holds the card.
    Reads and writes the store: in a thread."""
    card = board.get_card(card_id)
    if card["archived_at"] is not None:
        raise SendRefused(ARCHIVED)
    if revision is None or revision != card["revision"]:
        raise SendStale()
    note = _note(note)
    target = _target(target_id, peer)
    if _shown(offered_field, target.id) != send_targets.fingerprint(target):
        raise SendRefused(CHANGED)
    if not target.available:
        raise SendRefused(target.why_not)
    before = board.send_of(card_id)
    mine = before is not None and before["send_key"] == send_key
    if seen and not mine and seen != board.seen_state(card):
        raise SendStale()
    prompt = _prompt(card, target, base_url, note)
    retry = mine and board.may_have_started(before)
    if retry and target.kind == "hermes-local" and before["target_id"] == target.id:
        # Its chat had the card, or may have: a retry would be a second chat.
        raise SendRefused(LOCAL_TAKEN if couldnt_be_updated(before) else _may_have_started(before))
    # A row with no prior_for is from before rows kept the message (schema 8).
    kept = (mine and before["prior_for"]
            and (before["target_id"], before["target_fp"]) == (target.id, send_targets.fingerprint(target)))
    _reserve(card, target, revision, send_key, note, seen)
    return card, target, note, prompt, retry, before["note"] if kept else None


# ---------- starting it ----------

def _chat_job(job_id: str) -> dict:
    """The chat job a send here started, as chat.get_job has it ({} once it
    is gone): the seam tests patch, with _start_local_chat."""
    from app.services import chat

    return chat.get_job(job_id) or {}


async def _taken_or_ended(job_id: str, wait_s: float) -> dict:
    """The send's chat job once Hermes has the card (_taken) or the job is
    over (`done`: failed, or stopped), or as it is after *wait_s*."""
    deadline = time.monotonic() + wait_s
    while True:
        job = _chat_job(job_id)
        if not job or _taken(job) or job.get("done") or time.monotonic() >= deadline:
            return job
        await asyncio.sleep(SEND_SESSION_POLL_S)


async def _start_local_chat(prompt: str, project: str) -> str:
    """The id of a new chat job with Hermes here (chat.start_chat_job), or
    SendRefused when Hermes can't start one: the seam tests patch."""
    from app.services import chat

    # Hermes runs a first message that starts with "/" as a command; the
    # prompt's first line is the dashboard's own, so this never happens.
    if prompt.startswith("/"):
        raise AssertionError("a card's prompt must not start with /")
    # The card's project goes with it as a chat in that project sends it
    # (routers/chat.py): its context as it is now, a gone project none.
    context = await asyncio.to_thread(get_project_chat_context, project) if project else None
    text = chat_files.with_file_note(apply_project_chat_context(prompt, context))
    try:
        return chat.start_chat_job(text, None, visible_text=prompt, project=project)
    except (RuntimeError, ValueError) as error:
        raise SendRefused(NOT_STARTED.format(error=error)) from None


def _not_taken(job: dict) -> str:
    """Why a chat here ended without Hermes getting the card."""
    if job.get("error"):
        return NOT_STARTED.format(error=job["error"])
    return STOPPED_HERE if job.get("done") else GONE_HERE


def _never_delivered(job: dict) -> bool:
    """Whether a chat here that sent the prompt ended with an error that
    says Hermes never got it. Any other error may have come after Hermes
    did some of the work, and sending the card again could do it twice."""
    return bool(job.get("done") and job.get("error")) and job.get("error_code") in NEVER_DELIVERED


def _in_doubt(job: dict) -> bool:
    """Whether a chat here that sent the prompt is over with nothing from
    Hermes that says whether it got it: no word of the turn (`heard`), and no
    answer to the prompt, neither an end (`stop_reason`; a Stop pressed here
    may be `unconfirmed`) nor a failure with a code (`error_code`). Hermes
    exited, or said nothing for too long, or the dashboard is stopping, and
    its chats with it."""
    ended = job.get("stop_reason") and job.get("stop_outcome") != "unconfirmed"
    return bool(job.get("prompted") and job.get("done")) and not (job.get("heard") or ended or job.get("error_code"))


def _taken(job: dict) -> bool:
    """Whether Hermes here has the card, or may have. The prompt sent
    (`prompted`) isn't enough: Hermes's gateway can still turn it down, or be
    gone. It has once it said something of the turn (`heard`), and it may
    have when it answered the prompt in a way that doesn't rule it out."""
    return (bool(job.get("prompted") and (job.get("heard") or job.get("done")))
            and not _never_delivered(job) and not _in_doubt(job))


async def _looked_up(card: dict, job: dict) -> dict:
    """The send's chat job, heard from too when it is in doubt (_in_doubt)
    and Hermes's history has the card in that chat (_in_history)."""
    if not _in_doubt(job):
        return job
    try:
        found = await asyncio.to_thread(_in_history, job.get("session_id") or "", card["id"])
    except Exception:
        logger.warning("Hermes's history couldn't be read for card %s", card["id"], exc_info=True)
        return job
    return {**job, "heard": True} if found else job


def _doubt(job: dict) -> str:
    """Why it isn't known whether Hermes here got the card (_in_doubt). Without
    the chat's "Send the message again.": that could give Hermes the card twice."""
    error = (job.get("error") or "").removesuffix("Send the message again.").strip()
    return f"{IN_DOUBT_HERE}: {error}" if error else f"{IN_DOUBT_HERE}."


def _session_link(session: str) -> str:
    return f"/hermes?session={quote(session, safe='')}" if session else "/hermes"


def _taken_here(card: dict, target: SendTarget, job: dict) -> SendResult:
    """A send to Hermes here once Hermes has the card, or may have (_taken);
    a chat that has failed since says so in the warning."""
    label, place = _named(target)
    session = job.get("session_id") or ""
    failed = job.get("done") and job.get("error")
    return SendResult(
        card_id=card["id"], target_id=target.id, label=label, place=place, ref=session, kind=target.kind,
        link=_session_link(session),
        follow="" if session else "It shows under Past sessions once Hermes has set it up.",
        warning=FAILED_HERE.format(error=job["error"]) if failed else "",
    )


def _slug(title: str) -> str:
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:NAME_SLUG_CHARS].rstrip("-")


def _run_name(card: dict) -> str:
    """The run's name on the other machine: never one that reads as an option."""
    slug = _slug(card["title"])
    return f"card-{card['id']}-{slug}" if slug else f"card-{card['id']}"


def _send_id(send_key: str, target: SendTarget) -> str:
    """What the other machine knows this send by: the form's key and the
    agent it goes to. That machine keeps one start per id and answers a
    repeat with the first one's result, so the same form sent to another
    agent there (after a send that wasn't answered in time) has to be
    another send. A digest: whatever the key's length, the launcher takes it."""
    return hashlib.sha256(f"{send_key}\n{target.id}".encode()).hexdigest()[:40]


async def _start(card: dict, target: SendTarget, prompt: str, send_key: str, retry: bool) -> SendResult:
    """Start the prompt on the target on another machine and say where it
    runs; SendRefused when nothing started, SendMayHaveStarted when no
    answer says whether it did. A *retry* (the same form's send may have
    started) says so to the other machine, which then never starts it from
    a record of it that is gone: the Board holds such a send for ever, and
    that machine removes records after 14 days."""
    try:
        started = await asyncio.to_thread(send_transport.start, target, send_id=_send_id(send_key, target),
                                          prompt=prompt, name=_run_name(card),
                                          cwd=target.remote.cwd_for(card["repo"]), retry=retry)
    except send_transport.SendUnknown as error:
        raise SendMayHaveStarted(error.reason) from None
    except send_transport.NotStarted:
        # Check again closed this send there: nothing of it started, or ever will.
        raise NeverStarted(CLOSED.format(who=_who(target))) from None
    except send_transport.SendFailed as error:
        raise SendRefused(error.reason, unreachable=error.unreachable) from None
    return _result(card, target, started)


def _result(card: dict, target: SendTarget, started: send_transport.Started) -> SendResult:
    """A run the other machine started (a start, or Check again that found
    one): where it runs and how to follow it."""
    label, place = _named(target)
    result = {"card_id": card["id"], "target_id": target.id, "ref": started.ref, "warning": started.warning,
              "kind": target.kind, "again": started.again}
    if target.kind == "hermes-ssh":
        return SendResult(**result, label=label, place=place, link=f"/hermes?agent={target.agent.id}",
                          follow=f"It runs on {place}. Its chat shows on that agent's page after the next copy.")
    if target.device.agent == "claude" and started.ref:
        follow = f"To watch it or answer its questions on {place}: claude attach {started.ref}"
    elif started.log:
        follow = f"It runs on {place}. Its log there: {started.log}"
    else:
        follow = f"It runs on {place}."
    return SendResult(**result, label=label, place=place, follow=follow)


def link_label(link: str) -> str:
    """What a send's link is called: the chat it started here, or, for an
    agent on another machine, that agent's page (its chat shows there once
    the next copy is in)."""
    return "Open the chat" if link == "/hermes" or "session=" in link else "Open that agent's page"


def _comment(result: SendResult, note: str) -> str:
    """What the card's comment by the user says: where it went, the message,
    and how to follow it."""
    blocks = [f"Sent to {result.label} on {result.place}."]
    if note:
        blocks.append("\n".join(f"> {line}" if line else ">" for line in note.split("\n")))
    if result.link:
        blocks.append(f"[{link_label(result.link)}]({result.link})")
    if result.follow:
        blocks.append(result.follow)
    return "\n\n".join(blocks)


async def _marked(card: dict, target: SendTarget, note: str, result: SendResult, send_key: str) -> SendResult:
    """The card marked sent (board.mark_sent) once the agent has started:
    whatever its write says, the card was sent, and a write that failed, or
    what it left as it was (mark_sent's warnings), is said in the result's
    warning, after any the start gave. After a write that failed the card
    stays held, its send 'unknown' (board.mark_send_unknown): free again, it
    would be sent to a second agent."""
    warnings, unmarked = [result.warning], False
    try:
        marked = await asyncio.to_thread(board.mark_sent, card["id"], target.board_id, _comment(result, note), send_key)
        warnings += marked.get("warnings", [])
    except Exception as error:
        logger.warning("Card %s was sent to %s, but it couldn't be updated", card["id"], target.id, exc_info=True)
        warnings.append(f"{NOT_UPDATED}: {error}")
        unmarked = True
        await _unknown(card["id"], send_key, warnings[-1])
    board.record_note(f"Sent “{card['title']}” to {result.label} on {result.place}.")
    return replace(result, warning=" ".join(warning for warning in warnings if warning), unmarked=unmarked)


# ---------- one send per key ----------

def _forget_expired() -> None:
    """Drop the answers kept past their time. One still pending (Hermes here
    starting) stays until its chat says: the same form sent again then would
    start a second chat."""
    now = send_transport._now()
    for key in [key for key, (expires, answer) in _sent.items()
                if not isinstance(answer, asyncio.Future) and not answer.pending and expires <= now]:
        del _sent[key]


def _forget(key: tuple, running: asyncio.Future) -> None:
    if key in _sent and _sent[key][1] is running:
        del _sent[key]


async def _refused(card_id: int, send_key: str, key: tuple, running: asyncio.Future, error: BaseException,
                   first_note: str | None = None) -> None:
    """After a start that said nothing started: the card freed, or, when
    this was a retry of a send that may have started, still held for it, and
    said so, unless that machine says the send never started (NeverStarted)."""
    try:
        if not await _released(card_id, send_key, first_note, ended=isinstance(error, NeverStarted)):
            error = SendMayHaveStarted(f"{error} {STILL_UNKNOWN}", unreachable=getattr(error, "unreachable", False))
    finally:
        _failed(key, running, error)


def _who(target: SendTarget) -> str:
    return " on ".join(_named(target))


def _failed(key: tuple, running: asyncio.Future, error: BaseException) -> None:
    """A send that started nothing, or may have started (the launcher knows
    a send by its key), is forgotten, so the same form can try again, and a
    repeat waiting for it is told why."""
    _forget(key, running)
    running.set_exception(error if isinstance(error, Exception) else SendRefused(STOPPED))
    running.exception()  # retrieved: a send no repeat waited for logs nothing more


# The writes that end a send whose request went away (_later): each runs to
# its end, and is kept here until then.
_settling: set = set()


def _later(coroutine) -> asyncio.Task:
    """Run *coroutine* on its own, to its end, whatever becomes of the
    request that started it: a stopped request may await nothing more."""
    task = asyncio.ensure_future(coroutine)
    _settling.add(task)
    task.add_done_callback(_settling.discard)
    return task


async def _released(card_id: int, send_key: str, first_note: str | None = None, *, ended: bool = False) -> bool:
    """The card free again after a send that started nothing
    (board.release_send); False when the send's row stays 'unknown' (a
    retry of a send that may have started), with *first_note*, the message
    it had before this try, back in it. *ended*: that machine says the
    send never started, and never will, so an 'unknown' row of it ends too
    (board.drop_send). A release that fails leaves the card taken until its
    held_until (an 'unknown' row: until Check again or It didn't start)."""
    try:
        if ended:
            await asyncio.to_thread(board.drop_send, card_id, send_key)
        return await asyncio.to_thread(board.release_send, card_id, send_key, first_note)
    except Exception:
        logger.warning("Card %s couldn't be freed after a send that failed", card_id, exc_info=True)
        return True


async def _unknown(card_id: int, send_key: str, detail: str) -> None:
    """The send may have started: its row stays, as 'unknown'
    (board.mark_send_unknown). A write that fails leaves it 'sending' until
    its held_until, when a send to another machine counts as 'unknown'."""
    try:
        await asyncio.to_thread(board.mark_send_unknown, card_id, send_key, detail)
    except Exception:
        logger.warning("Card %s's send couldn't be marked as not known to have started", card_id, exc_info=True)


async def _undo_taken(prepared: asyncio.Future, card_id: int, send_key: str, key: tuple,
                      running: asyncio.Future) -> None:
    """After a request that went away while its card was being taken: free
    what the taking took (nothing was started), then forget the send."""
    try:
        if not prepared.cancelled() and prepared.exception() is None:
            *_, first_note = prepared.result()
            await _released(card_id, send_key, first_note)
    finally:
        _failed(key, running, asyncio.CancelledError())


async def _unknown_then_forget(card_id: int, send_key: str, detail: str, key: tuple, running: asyncio.Future,
                               error: BaseException) -> None:
    try:
        await _unknown(card_id, send_key, detail)
    finally:
        _failed(key, running, error)


async def send_card(card_id: int, target_id: str, note: str, send_key: str, revision: int | None,
                    peer: str, base_url: str, *, offered: str, seen: str = "") -> SendResult:
    """Send the card to the target; raises board.CardNotFound, SendRefused.
    `offered`, the form's record of what each choice it showed resolved to
    (offered()): a target that now resolves to another is refused (CHANGED).
    `seen`, its record of where the card stood (board.seen_state): a card
    that moved, changed hands or was commented on since is refused
    (SendStale), unless this form's own send holds it; '' checks nothing.

    The same (card, send_key) again answers with the first send's result,
    or waits for it while it runs, and starts nothing: a double-click, or a
    form sent again because its answer was lost, starts the agent once. A
    send that failed is forgotten, so the same form can try again. Another
    key's send of the card is refused while this one holds it
    (board.reserve_send): another tab, or the dialog opened again.

    A send that may have started (SendMayHaveStarted: the other machine
    gave no answer, or the request went away once the start was under way)
    keeps the card as 'unknown': the same form sent again asks the same
    agent under the same key, as a retry (a record of the send that is gone
    there starts nothing: _start), and is refused for any other agent. So
    does a form whose send to another machine this dashboard has no answer
    of, as after a restart mid-send (board.may_have_started). A request that
    goes away before anything started frees the card."""
    card_id = board._card_id(card_id)
    if not valid_send_key(send_key):
        raise SendRefused(BAD_KEY)
    key = (card_id, send_key)
    _forget_expired()
    if key in _sent:
        answer = _sent[key][1]
        # Shielded: a repeat whose request goes away must not stop the first.
        return await asyncio.shield(answer) if isinstance(answer, asyncio.Future) else answer
    running = asyncio.get_running_loop().create_future()
    _sent[key] = (send_transport._now() + SENT_TTL_S, running)
    # In a thread, which goes on if the request goes away meanwhile.
    prepared = asyncio.ensure_future(asyncio.to_thread(_prepared, card_id, target_id, note, revision, peer,
                                                       base_url, send_key, offered, seen))
    try:
        card, target, note, prompt, retry, first_note = await asyncio.shield(prepared)
    except asyncio.CancelledError:
        # Nothing was started: whatever the taking takes is freed once it
        # ends. A repeat of this form waits until then.
        prepared.add_done_callback(lambda done: _later(_undo_taken(done, card_id, send_key, key, running)))
        raise
    except BaseException as error:
        # Refused: nothing started, and the card wasn't taken (_reserve is
        # the last step, and one refused writes nothing).
        _failed(key, running, error)
        raise
    if target.kind == "hermes-local":
        result = await _sent_here(card, target, note, prompt, send_key, key, running)
        if result.pending:
            return result
        return await _kept(key, running, _marked(card, target, note, result, send_key), result)
    try:
        result = await _start(card, target, prompt, send_key, retry)
    except SendMayHaveStarted as error:
        # It may have started: the card stays held for this send, which the
        # same form (or Check again) can ask about. A repeat waits for that write.
        await asyncio.shield(_later(_unknown_then_forget(card_id, send_key, str(error), key, running, error)))
        raise
    except SendRefused as error:
        # Nothing started: the card is free for any form again, unless this
        # was a retry of a send that may have started. A repeat of this
        # form waits until then, so the release can't end its send.
        await asyncio.shield(_later(_refused(card_id, send_key, key, running, error, first_note)))
        raise running.exception() from None
    except asyncio.CancelledError:
        # Stopped once the start was under way: it may have started.
        detail = STOPPED_UNKNOWN.format(who=_who(target))
        _later(_unknown_then_forget(card_id, send_key, detail, key, running,
                                    SendMayHaveStarted(f"{detail} {CHECK_AGAIN}")))
        raise
    except Exception:
        # A failure that says nothing of the start: it may have started.
        logger.warning("Sending card %s to %s failed as it started", card_id, target.id, exc_info=True)
        detail = FAILED_UNKNOWN.format(who=_who(target))
        error = SendMayHaveStarted(f"{detail} {CHECK_AGAIN}")
        await asyncio.shield(_later(_unknown_then_forget(card_id, send_key, detail, key, running, error)))
        raise error from None
    except BaseException as error:
        _failed(key, running, error)
        raise
    # The message the agent got: the first try's, when that is what started.
    said = first_note if result.again and first_note is not None else note
    return await _kept(key, running, _marked(card, target, said, result, send_key), result)


async def _kept(key: tuple, running: asyncio.Future, marking, result: SendResult) -> SendResult:
    """Started: from here on the key answers with this send, even if what
    follows (*marking*, the card's write) is stopped, so the same form never
    starts the agent again."""
    try:
        result = await marking
    finally:
        _sent[key] = (send_transport._now() + SENT_TTL_S, result)
        running.set_result(result)
    return result


# ---------- Hermes here ----------

async def _sent_here(card: dict, target: SendTarget, note: str, prompt: str, send_key: str, key: tuple,
                     running: asyncio.Future) -> SendResult:
    """Start a chat with Hermes here and wait up to SEND_SESSION_WAIT_S for
    Hermes to have the card (_taken): then it is started (the caller marks
    the card). A chat that ends without is refused, and the card freed, or
    held when that is in doubt (_in_doubt: SendMayHaveStarted). One that does
    neither is pending: the card stays held, and _follow_here finishes the
    send when the chat does. So is one whose request goes away once the chat
    is under way; one that goes away before frees the card."""
    try:
        job_id = await _start_local_chat(prompt, card["project_slug"])
        # Set before this next awaits: the chat's task can't have run by then.
        _chat_job(job_id)["before_prompt"] = partial(_about_to_prompt, card["id"], send_key, job_id)
    except asyncio.CancelledError as error:
        _later(_refused(card["id"], send_key, key, running, error))
        raise
    except Exception as error:
        if not isinstance(error, SendRefused):
            logger.warning("Hermes here couldn't start a chat for card %s", card["id"], exc_info=True)
            error = SendRefused(NOT_STARTED.format(error=type(error).__name__))
        await asyncio.shield(_later(_refused(card["id"], send_key, key, running, error)))
        raise running.exception() from None
    try:
        job = await _looked_up(card, await _taken_or_ended(job_id, SEND_SESSION_WAIT_S))
    except asyncio.CancelledError:
        # The chat is under way: it is followed as one still starting.
        _later(_hold(card["id"], send_key, target))
        _pending(card, target, note, send_key, key, running, job_id)
        raise
    if _taken(job):
        return _taken_here(card, target, job)
    if _in_doubt(job):
        error = SendMayHaveStarted(f"{_doubt(job)} {OPEN_AGAIN}")
        detail = _with_chat(_doubt(job), job)
        await asyncio.shield(_later(_unknown_then_forget(card["id"], send_key, detail, key, running, error)))
        raise running.exception() from None
    if not job or job.get("done"):
        # A chat that is gone says nothing of whether Hermes got the card.
        error = NeverStarted(_not_taken(job)) if job else SendRefused(GONE_HERE)
        await asyncio.shield(_later(_refused(card["id"], send_key, key, running, error)))
        raise running.exception() from None
    try:
        # The card's row says so before the answer does.
        await asyncio.shield(_later(_hold(card["id"], send_key, target)))
    finally:
        pending = _pending(card, target, note, send_key, key, running, job_id)
    return pending


async def _about_to_prompt(card_id: int, send_key: str, job_id: str) -> str:
    """The chat of a send to Hermes here is about to send Hermes the card
    (chat._prompt_until_stalled waits for this): from now on Hermes may have
    it, and goes on with it if the dashboard stops. So the card's row says
    first that it may have started, and in which chat (_chat_here), and never
    frees the card by itself (board.mark_send_unknown): it ends when the chat
    says more (_sent_here, _follow_here), and until then the send is on its
    way (on_its_way). Returns "" then. If that can't be written, or the row isn't
    this send's any more (the card was deleted, or another send has it), it
    returns why: the chat ends with that instead, and Hermes gets nothing."""
    detail = _with_chat(GIVEN_HERE, _chat_job(job_id))
    try:
        if await asyncio.to_thread(board.mark_send_unknown, card_id, send_key, detail):
            return ""
    except Exception:
        logger.warning("Card %s's send to Hermes here couldn't be written down: its chat is stopped", card_id,
                       exc_info=True)
        return NOT_WRITTEN_HERE
    logger.warning("Card %s isn't held for its send to Hermes here any more: its chat is stopped", card_id)
    return NOT_HELD_HERE


def _with_chat(detail: str, job: dict) -> str:
    """An 'unknown' row's detail for a send to Hermes here, with its chat at the end (_chat_here)."""
    return detail + CHAT_HERE.format(session=job["session_id"]) if job.get("session_id") else detail


def _pending(card: dict, target: SendTarget, note: str, send_key: str, key: tuple, running: asyncio.Future,
             job_id: str) -> SendResult:
    """The send is pending: the key answers so until the chat says more, and
    a task of its own follows the chat (_follow_here)."""
    label, place = _named(target)
    pending = SendResult(card_id=card["id"], target_id=target.id, label=label, place=place, kind=target.kind,
                         link="/hermes", follow=STILL_STARTING, pending=True)
    _sent[key] = (send_transport._now() + SENT_TTL_S, pending)
    running.set_result(pending)
    _later(_follow_here(card, target, note, send_key, key, job_id, pending))
    return pending


async def _hold(card_id: int, send_key: str, target: SendTarget) -> None:
    """Keep the card held for a send here whose chat is still starting
    (board.hold_send): longest_send_s from now, with the row saying why. A
    write that fails is tried again at the next renewal. Once the chat has
    sent Hermes the card its row never runs out (_about_to_prompt), and this
    changes nothing."""
    try:
        await asyncio.to_thread(board.hold_send, card_id, send_key, longest_send_s(target), STILL_STARTING)
    except Exception:
        logger.warning("Card %s's hold for Hermes here couldn't be renewed", card_id, exc_info=True)


async def _follow_here(card: dict, target: SendTarget, note: str, send_key: str, key: tuple, job_id: str,
                       pending: SendResult) -> None:
    """Finish a send to Hermes here that was still starting: once Hermes has
    the card (_taken), it is marked sent (the same comment and result as a
    send that waited for it); once the chat ended without, the card is free
    again and the Board says why (board.record_note, as a move that failed is
    said), or, in doubt (_in_doubt), stays held, and the Board says that.
    Meanwhile the card's hold is renewed every LOCAL_RENEW_S. If the dashboard
    stops first, nothing renews it: the card is held until its held_until,
    then free (the chat stopped with the dashboard), unless Hermes may have it
    already (_about_to_prompt)."""
    try:
        renewed = time.monotonic()
        while True:
            job = _chat_job(job_id)
            if not job or _taken(job) or job.get("done"):
                break
            if time.monotonic() - renewed >= LOCAL_RENEW_S:
                await _hold(card["id"], send_key, target)
                renewed = time.monotonic()
            await asyncio.sleep(LOCAL_FOLLOW_POLL_S)
        job = await _looked_up(card, job)
        if _taken(job):
            result = await _marked(card, target, note, _taken_here(card, target, job), send_key)
            _settle_pending(key, pending, result)
            if result.warning:
                # No Sent view says it: the dialog answered before Hermes had the card.
                board.record_note(f"Sent “{card['title']}” to {result.label} on {result.place}. {result.warning}")
            return
        if _in_doubt(job):
            await _unknown(card["id"], send_key, _with_chat(_doubt(job), job))
            _settle_pending(key, pending, None)
            board.record_note(f"“{card['title']}” may not have been sent. {_doubt(job)} {OPEN_AGAIN}", ok=False)
            return
        reason = _not_taken(job)
        # A chat that is gone says nothing of whether Hermes got the card.
        await _released(card["id"], send_key, ended=bool(job))
        _settle_pending(key, pending, None)
        board.record_note(f"“{card['title']}” wasn't sent. {reason}", ok=False)
    except Exception:
        logger.warning("Following Hermes's chat for card %s failed", card["id"], exc_info=True)


def _settle_pending(key: tuple, pending: SendResult, result: SendResult | None) -> None:
    """The key answers with *result* from now on (None: forgotten, so the
    same form can send again), unless another send took its place."""
    if key not in _sent or _sent[key][1] is not pending:
        return
    if result is None:
        del _sent[key]
    else:
        _sent[key] = (send_transport._now() + SENT_TTL_S, result)


# ---------- a send that may have started ----------

def _asked(send: dict, peer: str) -> tuple[SendTarget | None, str]:
    """The agent an 'unknown' send went to, as this device can ask it again
    (Check again), and "", or None and why it can't be: it must be the very
    agent the send went to (the fingerprint its row recorded)."""
    try:
        target = send_targets.get_target(send["target_id"], peer)
    except send_targets.UnknownTarget:
        target = None
    if target is None or not target.available or send_targets.fingerprint(target) != send["target_fp"]:
        return None, CANT_CHECK.format(who=sent_to(send))
    return target, ""


def why_not_checked(send: dict, peer: str) -> str:
    """Why the agent an 'unknown' send went to can't be asked again from
    this device (Check again), "" when it can (_asked). Hermes here isn't
    asked: its history is looked in, for a row that says which chat."""
    target, why_not = _asked(send, peer)
    if target is not None and target.kind == "hermes-local" and not (couldnt_be_updated(send) or _chat_here(send)):
        return NO_CHAT_HERE
    return why_not


def _chat_here(send: dict) -> str:
    """The chat that a send to Hermes here was giving the card to when the
    dashboard stopped, or that ended in doubt, as its row says (_with_chat), or ""."""
    named = _CHAT_HERE.search(send["detail"])
    return named[1] if named else ""


def chat_link(send: dict) -> str:
    """Where that chat can be opened, or ""."""
    return _session_link(_chat_here(send)) if _chat_here(send) else ""


def why_unknown(send: dict) -> str:
    """Why an 'unknown' send is, for its Send step: its row's detail without
    the chat it names, or "" when no more is known than the step says itself."""
    detail = _CHAT_HERE.sub("", send["detail"])
    return "" if detail == GIVEN_HERE else detail


def _in_history(session: str, card_id: int) -> bool:
    """Whether Hermes's history has the card in the chat *session*: a
    message Hermes was given there that holds the first words of the card's
    prompt. That chat is one send's own (_start_local_chat starts a new one),
    so an earlier send of the card is never taken for it. Raises
    StateDbUnavailable or sqlite3.Error when the history can't be read."""
    return bool(query_state_db(
        "SELECT 1 FROM messages WHERE session_id = ? AND role = 'user' AND instr(content, ?) > 0 LIMIT 1",
        (session, board.prompt_opening(card_id))))


def _sent_before(card: dict, target: SendTarget, send: dict, answer: SendResult | None) -> SendResult:
    """A send to Hermes here whose card wasn't marked, for that write to be
    made now (check_send), or SendMayHaveStarted when nothing shows that
    Hermes got the card. It did when only the card's write failed
    (_marked): then it is as it was answered (*answer*, while it is kept),
    or no more than that it was sent. When the dashboard stopped before
    Hermes answered, or its chat ended in doubt (_in_doubt), Hermes's history
    has to have it."""
    if answer is not None:
        return replace(answer, warning=answer.warning.partition(NOT_UPDATED)[0].strip(), unmarked=False)
    if couldnt_be_updated(send):
        return replace(_taken_here(card, target, {}), follow=LOOK_HERE)
    session = _chat_here(send)
    if not session:
        raise SendMayHaveStarted(f"{NO_CHAT_HERE} {CHECK_UNKNOWN}")
    try:
        found = _in_history(session, card["id"])
    except (StateDbUnavailable, sqlite3.Error):
        logger.warning("Hermes's history couldn't be read for card %s", card["id"], exc_info=True)
        raise SendMayHaveStarted(NO_HISTORY) from None
    if not found:
        raise SendMayHaveStarted(NOT_IN_HISTORY)
    return _taken_here(card, target, {"session_id": session})


def _check_here(card: dict, target: SendTarget, send: dict, answer: SendResult | None, confirmed: bool) -> SendResult:
    """What Check again, or It started (*confirmed*), marks a send to
    Hermes here with (_sent_before). The user's word is taken only where
    nothing shows it, and the card says that it is that."""
    try:
        return _sent_before(card, target, send, answer)
    except SendMayHaveStarted:
        if not confirmed:
            raise
        return replace(_taken_here(card, target, {"session_id": _chat_here(send)}), follow=BY_HAND)


async def check_send(card_id: int, send_key: str, peer: str, *, confirmed: bool = False) -> SendResult:
    """Check again: ask the agent a send of the card went to, which may
    have started there, what that send did (send_transport.query: the other
    machine reads its record of the send, known by the form's key, and
    starts nothing). Raises board.CardNotFound; NeverStarted when that
    machine says the send never started, which it says only once it has
    closed that send, so that no start of it starts anything there after
    (its row ends, and the card is free for a Send the user makes);
    SendRefused (the send isn't waiting any more, or that agent can't be
    asked from here); SendMayHaveStarted (still no answer that says, or that
    machine couldn't close the send: the card stays held).

    Hermes here isn't asked: a send to it is 'unknown' because the card's
    write failed once Hermes had the card (_marked), which is made now, or
    because the dashboard stopped before Hermes answered (_about_to_prompt),
    or the chat ended without an answer of Hermes's (_in_doubt). Then the card
    is marked only if Hermes's history has it in that send's chat
    (_sent_before), or if the user, told that this isn't known, has looked
    and says that it started (*confirmed*, It started; an agent on another
    machine is asked all the same).

    A check sends nothing: no card, no message, no prompt. A send it finds
    started is marked as a send is (_marked), once, with the message the
    send's row kept, and its result answers that form's key as
    a send's does (_sent), so the form sent again starts nothing."""
    card_id = board._card_id(card_id)
    send = await asyncio.to_thread(board.send_of, card_id)
    if send is None or send["send_key"] != send_key or send["state"] != "unknown":
        await asyncio.to_thread(board.get_card, card_id, with_comments=False)  # CardNotFound when it is gone
        raise SendRefused(NOT_WAITING)
    target, why_not = await asyncio.to_thread(_asked, send, peer)
    if why_not:
        raise SendRefused(why_not)
    card = await asyncio.to_thread(board.get_card, card_id, with_comments=False)
    key = (card_id, send_key)
    _forget_expired()
    answer = _sent[key][1] if key in _sent else None
    # That form's own send (or another check) is under way or answered: its answer is this one's.
    if isinstance(answer, asyncio.Future):
        return await asyncio.shield(answer)
    if answer is not None and not answer.unmarked:
        return answer
    running = asyncio.get_running_loop().create_future()
    _sent[key] = (send_transport._now() + SENT_TTL_S, running)
    if target.kind == "hermes-local":
        try:
            result = await asyncio.to_thread(_check_here, card, target, send, answer, confirmed)
        except BaseException as error:
            # Nothing shows that Hermes got the card, or the check was stopped: the row stays as it is.
            _failed(key, running, error)
            raise
        return await _kept(key, running, _marked(card, target, send["note"], result, send_key), result)
    try:
        started = await asyncio.to_thread(send_transport.query, target, send_id=_send_id(send_key, target))
    except send_transport.NotStarted:
        await asyncio.shield(_later(_never_started(card_id, send, key, running)))
        raise running.exception() from None
    except send_transport.SendUnknown as error:
        # Still no answer that says: the card stays held, its row saying why.
        unsure = SendMayHaveStarted(error.reason)
        await asyncio.shield(_later(_unknown_then_forget(card_id, send_key, error.reason, key, running, unsure)))
        raise unsure from None
    except send_transport.SendFailed as error:
        # The check itself failed (unreachable, say): it says nothing of the send.
        unsure = SendMayHaveStarted(f"{error.reason} {CHECK_UNKNOWN}", unreachable=error.unreachable)
        _failed(key, running, unsure)
        raise unsure from None
    except Exception:
        logger.warning("Checking card %s's send to %s failed", card_id, target.id, exc_info=True)
        unsure = SendMayHaveStarted(f"{CHECK_FAILED.format(who=sent_to(send))} {CHECK_UNKNOWN}")
        _failed(key, running, unsure)
        raise unsure from None
    except BaseException as error:
        # Stopped (the request went away): nothing was asked to start, and the row stays as it is.
        _failed(key, running, error)
        raise
    result = _result(card, target, started)
    return await _kept(key, running, _marked(card, target, send["note"], result, send_key), result)


async def _never_started(card_id: int, send: dict, key: tuple, running: asyncio.Future) -> None:
    """After Check again found that the send never started: its row ends
    (board.drop_send) and the check says so (NeverStarted), or, when an
    answer or the user ended it meanwhile, that it isn't waiting any more.
    A write that fails leaves the card held, and says how to free it."""
    error = SendRefused(NOT_WAITING)
    try:
        if await asyncio.to_thread(board.drop_send, card_id, send["send_key"]):
            error = NeverStarted(NEVER_STARTED.format(who=sent_to(send)))
    except Exception:
        logger.warning("Card %s couldn't be freed after its send was found never to have started", card_id,
                       exc_info=True)
        error = SendRefused(NOT_FREED.format(who=sent_to(send)))
    finally:
        _failed(key, running, error)
