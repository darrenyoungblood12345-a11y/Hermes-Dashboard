"""ACP chat bridge — true token streaming via `hermes acp` (stdio JSON-RPC).

Replaces the buffered `hermes chat -q` subprocess-per-turn bridge. One
persistent `hermes acp` child process serves all dashboard chat turns; its
AgentMessageChunk deltas land in per-turn buffers that the SSE endpoint
drains as they arrive, so tokens reach the browser while the model is still
generating.

Verified against agent-client-protocol==0.9.0 / hermes v0.23 (its ACP adapter
is a client of the profile's gateway, acp_adapter/gateway_server.py):
- new_session() returns UUID session ids, persisted in the shared state.db.
- resume_session() refuses ("not_found") a session the gateway won't hand
  over. It keeps the session under its logical id and answers prompts, and
  sends their updates, under the id it was resumed with: a turn prompts and
  routes by that id. field_meta["hermes"]["sessionProvenance"]
  ["currentHermesSessionId"] is the logical session's compression tip, which
  only state.db reads need (see hermes_session_id).
- A session stays loaded on the child that resumed it, so a follow-up there
  skips the resume, and with it the full replay (see _DashboardACPClient.loaded).
- A prompt Hermes won't or couldn't run fails with a JSON-RPC error whose
  data "details" says why (see turn_failure); none ends in "refusal".
- Hermes streams a turn's text with its message's id; a chunk without one is
  Hermes's own words: a command's answer, or a notice during a turn.
- resume replays prior history through the same session_update callback,
  sent BEFORE the resume_session() response. The acp connection runs each
  notification as a task of its own, so a response can wake its caller before
  the updates sent ahead of it have run. A job is registered for a session id
  only once the replay has run, so replay chunks are never streamed, and stays
  registered until its reply's last chunks have run
  (see _settle_session_updates).
- Tool permission requests are brokered to the active dashboard turn and
  remain fail-closed when no matching turn is active.
- Hermes also runs turns nobody sent from here: a /goal or /loop
  continuation, a heartbeat, a steer's follow-up, a prompt queued in Hermes
  (B13). One that streams on a session this child holds, while no dashboard
  turn uses that session, is followed as an "owner turn" (see
  _start_owner_turn): a job of its own that the chat shows as started by
  Hermes, until Hermes stored its reply, it went quiet, or a dashboard turn
  takes the session over.
- The client renders forms (clientCapabilities.elicitation.form, sent raw:
  acp 0.9.0's typed model drops it), so Hermes asks its clarify questions as
  `elicitation/create`, which a typed answer can reach (M3, round 12).
"""
import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

from app import settings
from app.agent_context import require_local
from app.config import load_config_yaml
from app.hermes_cli import HERMES_BIN
from app.markdown import render_chat_markdown, render_hermes_markdown
from app.services.chat_events import SESSION_STATE_EVENTS, serialize_acp_update
from app.services.chat_files import carry_attachments, message_label, with_file_note
from app.services.projects import apply_project_chat_context, get_project_chat_context
from app.services.version import installed_hermes

logger = logging.getLogger(__name__)

# A turn is cancelled after this long WITHOUT PROGRESS, not after this long in
# total: any update or approval request for it restarts the clock, and the
# clock stops while an approval waits on the user (see _prompt_until_stalled).
PROMPT_TIMEOUT_S = 300
# A tool call Hermes reported in progress can stay quiet far longer: a
# delegated subagent, or a terminal command given a longer timeout, sends
# nothing until it ends. While one runs, a turn may go as long without progress
# as Hermes's limit for an agent run in the gateway, `agent.gateway_timeout`.
DEFAULT_GATEWAY_TIMEOUT_S = 1800
# How long a cancelled turn gets to wind down before Hermes counts as hung.
PROMPT_CANCEL_GRACE_S = 15
# How long a finished job is kept (for its stream, Retry and the jobs view),
# counted from when it finished: a turn has no total time limit.
JOB_TTL_S = 900
# Session setup (resume/new) and ACP handshake get their own bounded timeout.
# Without it a wedged-but-running `hermes acp` child (returncode None, conn
# open) hangs every turn at "preparing the run" forever, exactly as observed
# 2026-09-15 after four days uptime.
SESSION_SETUP_TIMEOUT_S = 45
ACP_INITIALIZE_TIMEOUT_S = 45
# Before its gateway (v0.22.3) Hermes stopped a prompt it wouldn't run with
# stop_reason "refusal": it resumed only its own ACP sessions, so a cron or
# Discord id got a throwaway session and its prompt was refused with no text.
# The gateway refuses session.resume, or the prompt, itself ("not_found") for
# a session it won't hand over, such as a messaging chat or one of another
# profile. Either is a failed turn, not an empty answer.
REFUSED_TURN_ERROR = (
    "Hermes refused this turn. If this chat continues a past session Hermes "
    "can't resume here, such as a Discord one, start a new chat and send "
    "your message again."
)
STALLED_TURN_ERROR = (
    "Hermes stopped making progress on this turn, so it was cancelled. "
    "Send the message again."
)
# A stalled turn web chat couldn't cancel: Hermes's cancel reaches only the
# session's newest prompt, a /steer it queued behind the turn (F2b, round 16).
UNCANCELLED_STALL_ERROR = (
    "Hermes stopped making progress on this turn. Web chat couldn't cancel it: Hermes queued your "
    "/steer behind it as this chat's next message, and a cancel from here would reach that instead. "
    "Hermes may still finish it; this chat's next message waits for that."
)
# The message a stopped turn's unfinished prompt held up, once Hermes sent
# nothing on it for as long as a run may take (F4, round 16).
UNFINISHED_PROMPT_ERROR = (
    "Hermes never ended this chat's previous run after it was stopped, and has sent nothing on it for "
    "longer than a run may take, so this message wasn't sent. Retry sends it now."
)
# What a run shows once a /steer sent into it became Hermes's next prompt
# while it still runs (F2b, round 16): Hermes's cancel reaches only that one.
STEER_QUEUED_NOTE = (
    "Hermes queued your /steer as this chat's next message instead of handing it to this run (the run "
    "hadn't started in Hermes yet, or was ending). Until this run ends, web chat can't stop it: a stop "
    "sent from here would cancel the steer instead. The run goes on, and the steer runs after it."
)
# Max JSON-RPC line read from the child's stdout. `hermes acp` reads ours with
# the ACP library's 50 MB limit (acp.core.DEFAULT_STDIO_BUFFER_LIMIT_BYTES);
# asyncio's 64 KiB default killed the receive loop on the first longer line —
# a big message replayed on resume, raw MCP output, a write_file diff.
ACP_STREAM_LIMIT_BYTES = 50 * 1024 * 1024
# How often the bridge checks that its `hermes acp` child still runs (see
# _end_receive_when_hermes_exits): a turn on a child that died fails within
# twice this long.
HERMES_EXIT_POLL_S = 0.5
# Tool call statuses after which the call no longer runs.
TOOL_ENDED_STATUSES = frozenset({"completed", "failed", "denied", "cancelled"})

# Turns Hermes started itself (B13, see _start_owner_turn). ACP has no "turn
# ended" update for them, so one ends once Hermes has stored its reply
# (chat_reads.finished_since, read when it has been quiet OWNER_TURN_QUIET_S
# with no tool call running, and again every OWNER_TURN_RECHECK_S), or when it
# sent nothing for OWNER_TURN_IDLE_S (a running tool call: Hermes's gateway
# limit), or a dashboard turn takes its session.
OWNER_TURN_QUIET_S = 3.0
OWNER_TURN_RECHECK_S = 10.0
OWNER_TURN_IDLE_S = 120.0
OWNER_TURN_POLL_S = 1.0
# How long an owner turn that ended is still offered to the chat open on its
# session (owner_turn_jobs): one that ran between two of its polls shows too.
OWNER_TURN_ANNOUNCE_S = 60.0
# Ended owner turns kept per session (besides the job TTL): a /loop that
# ticks every minute keeps no more than these.
MAX_OWNER_TURNS_KEPT = 3
OWNER_TURN_TEXT = "(started by Hermes)"
# Why an owner turn's live view ended before Hermes stored its reply.
OWNER_TURN_END_NOTES = {
    "idle": "Hermes sent nothing more for a while, so this live view stopped following the run. "
            "The chat's history shows the rest once Hermes is done.",
    "handed_over": "A message sent from this chat took over its live view. Hermes runs that message "
                   "after this run, so what is left of this run may show in that message's run.",
    "lost": "The dashboard's connection to Hermes restarted, so this live view stopped. The chat's "
            "history shows the rest once Hermes is done.",
}
# A turn's reasoning (thought chunks) kept for its stream; the rest is not shown.
MAX_THOUGHT_CHARS = 20_000
# Plan updates (Hermes's todo list, sent whole each time) kept for a turn's stream.
MAX_PLAN_UPDATES = 100
# Update kinds that start an owner turn: a turn's text (a chunk with its
# message's id), reasoning, a tool call or a todo list. A chunk without an id
# is a notice, and the rest are about the session, or close what a turn left.
_OWNER_TURN_KINDS = frozenset({"agent_message_chunk", "agent_thought_chunk", "tool_call", "plan"})
# Updates about the session, not a turn (chat_events SESSION_STATE_EVENTS).
_SESSION_STATE_KINDS = frozenset({"usage_update", "current_mode_update", "config_option_update",
                                  "available_commands_update", "session_info_update"})


def build_run_meta() -> dict:
    """Return fresh model/provider metadata for a newly submitted chat turn."""
    from app.services.model import get_current_model
    from app.services.reasoning import get_reasoning_effort

    # Model changes can happen outside the dashboard; config.yaml is re-read
    # when it changes. Only config is needed here — never state.db, so a chat
    # send can't fail (or block the event loop) on the session store.
    current = get_current_model()
    return {
        "status": "working",
        "model": current["default"],
        "model_display": current["display_name"],
        "provider": current["provider"],
        "provider_display": current["provider_display"],
        "reasoning": get_reasoning_effort(),
        "session_id": "",
    }


class _SessionTurnLock:
    """A session's turn lock, and how many turns hold or wait on it."""

    __slots__ = ("lock", "users")

    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


# Changed only on the event loop (sends add jobs, _prune_jobs drops them). A
# reader that can run in a worker thread, i.e. under a sync route, iterates a
# snapshot, list(_jobs.values()): one C call that no thread switch can split.
# Iterating the dict itself there fails with "dictionary changed size during
# iteration" whenever a send lands mid-read.
_jobs: dict[str, dict] = {}
_bridge = None
_bridge_lock: asyncio.Lock | None = None
# Only sessions that a turn holds or waits on (see _session_turn_lock).
_session_turn_locks: dict[str, _SessionTurnLock] = {}
# Per-session FIFO job queues (job_id strings).  Only "waiting" jobs live here;
# the head dequeues when the session slot opens.
_session_queues: dict[str, list[str]] = {}
# Bound: max waiting jobs per session + max total waiting jobs.
MAX_QUEUED_PER_SESSION = 20
MAX_QUEUED_TOTAL = 200


def _push_session_job(job: dict) -> str | None:
    """Try to make *job* the active worker for its session.

    Returns None if another job already owns the session slot (the caller
    should add this job to the waiting queue).  A full slot is returned so the
    caller can safely detect the "must-queue" case from the job id alone.
    """
    session_key = job.get("requested_session_id") or ""
    if not session_key:
        return None
    alive = _session_queues.get(session_key)
    if alive and alive[0] != job["job_id"]:
        return alive[0]  # slot occupied
    return None


def _get_bridge_lock() -> asyncio.Lock:
    # Created lazily so the lock binds to uvicorn's running loop.
    global _bridge_lock
    if _bridge_lock is None:
        _bridge_lock = asyncio.Lock()
    return _bridge_lock


@contextlib.asynccontextmanager
async def _session_turn_lock(session_key: str):
    """Serialize prompts that target the same persisted ACP session.

    The lock is dropped once no turn holds or waits on it: every new chat
    takes two keys (see _run_chat_turn), so keeping them would grow the table
    for as long as the dashboard runs.
    """
    entry = _session_turn_locks.get(session_key)
    if entry is None:
        entry = _session_turn_locks[session_key] = _SessionTurnLock()
    entry.users += 1
    try:
        async with entry.lock:
            yield
    finally:
        entry.users -= 1
        if not entry.users and _session_turn_locks.get(session_key) is entry:
            del _session_turn_locks[session_key]


def _job_command(job: dict) -> str:
    """The Hermes command the job's prompt is ("/compress"), "" for a
    message. The router marks the commands it forwards plain_text."""
    command = command_of(job.get("text_in") or "")
    return command or ("this command" if job.get("plain_text") else "")


def _is_command_job(job: dict) -> bool:
    """Whether the job's prompt is a Hermes command, whose answer is Hermes's
    own words."""
    return bool(_job_command(job))


def _notice_event(text: str) -> dict | None:
    """A note for the run's timeline: words Hermes sent outside the answer."""
    text = text.strip()
    if not text:
        return None
    return {"event": "notice", "data": {"text": text, "html": render_hermes_markdown(text)}}


class _DashboardACPClient:
    """Route ACP updates and approvals to the active job for each session."""

    def __init__(self):
        self.active: dict[str, dict] = {}
        # When Hermes last sent an update or approval request, for any session:
        # the sign of life that tells a hung child from one slow turn.
        self.last_heard = 0.0
        # The same, by session: how long a prompt nobody follows any more
        # (unfinished, below) has been quiet.
        self.heard_on: dict[str, float] = {}
        # A prompt whose turn gave up on it while Hermes ignored the cancel,
        # by session (see _prompt_until_stalled). Updates carry no prompt id,
        # so its late output can't be told from a newer prompt's: the
        # session's next turn waits until Hermes answers it, and meanwhile no
        # turn takes the session's updates.
        self.unfinished: dict[str, asyncio.Future] = {}
        # Every prompt held so (see holds), until Hermes answers it.
        self.kept: set[asyncio.Future] = set()
        # The sessions whose unfinished prompt is waited on patiently
        # (keep_unfinished).
        self.patient: set[str] = set()
        # The one-line answers expected from a /steer sent into a session's
        # running turn (steer_running_turn), by session: Hermes sends it on
        # the turn's own update stream, so it is taken out of there.
        self.expected_acks: dict[str, list[tuple[str, asyncio.Future]]] = {}
        # The sessions a child has set up (resumed or created), by the id the
        # dashboard prompts them with: session id -> (that child's connection,
        # the logical session's compression tip). Hermes keeps a session it
        # set up for as long as the child runs, so a follow-up there needs no
        # resume, which replays the whole transcript (see mark_loaded).
        self.loaded: dict[str, tuple[object, str]] = {}
        # Whether this Hermes marks a turn's text with its message's id (v0.23
        # does). Until a chunk with one comes, a chunk without one is a turn's
        # own text, as before v0.23.
        self.message_ids_seen = False
        # The turn Hermes started itself that is followed on each session
        # (B13, see _start_owner_turn), while it runs.
        self.owner_turns: dict[str, dict] = {}
        # The latest of each session's state updates (SESSION_STATE_EVENTS):
        # its edit approval mode and context usage, whenever Hermes sent them.
        self.session_state: dict[str, dict] = {}
        # The bridge this client serves, if any (an owner turn uses its child).
        self.bridge = None

    def mark_loaded(self, conn, session_id: str, tip: str) -> None:
        """*conn*'s child has just set *session_id* up.

        Hermes answers and routes a session by the latest id it was resumed
        with: one resumed under another id of the same logical session (its
        compression tip, a reset segment) is addressed by that id from now
        on, so the others need a resume again. They share the tip."""
        for other, (other_conn, other_tip) in list(self.loaded.items()):
            if other != session_id and (other_conn is not conn or other_tip == tip):
                del self.loaded[other]
        self.loaded[session_id] = (conn, tip)

    def is_loaded(self, conn, session_id: str) -> bool:
        """Whether *conn*'s child holds *session_id* (see mark_loaded)."""
        entry = self.loaded.get(session_id)
        return entry is not None and entry[0] is conn

    def forget_loaded(self, session_id: str) -> None:
        self.loaded.pop(session_id, None)

    def expect_ack(self, session_id: str, text: str) -> asyncio.Future:
        """A future that gets *text* once Hermes sends exactly that message
        chunk on *session_id*; the chunk then goes to no turn."""
        ack = asyncio.get_running_loop().create_future()
        self.expected_acks.setdefault(session_id, []).append((text, ack))
        return ack

    def drop_ack(self, session_id: str, ack: asyncio.Future) -> None:
        """Stop expecting *ack*: from now on its text is the turn's again."""
        expected = [item for item in self.expected_acks.get(session_id, []) if item[1] is not ack]
        if expected:
            self.expected_acks[session_id] = expected
        else:
            self.expected_acks.pop(session_id, None)

    def _take_ack(self, session_id: str, text: str) -> bool:
        """Whether *text* is an expected ack on *session_id* (and is taken)."""
        for expected, ack in self.expected_acks.get(session_id, []):
            if not ack.done() and text.strip() == expected:
                ack.set_result(expected)
                self.drop_ack(session_id, ack)
                return True
        return False

    def keep_unfinished(self, session_id: str, prompt: asyncio.Future, quiet_since: float | None = None,
                        patient: bool = False) -> None:
        """Hold *session_id* for *prompt*, which Hermes still runs, until
        Hermes answers it or the child is closed. One the session is held
        for already keeps it held too: Hermes runs them in turn.

        *patient*: the prompt is waited on as long as Hermes may work on it
        (see wait_for_unfinished): one a Stop ended here, which Hermes may be
        slow to end (a long tool call). Otherwise it is one Hermes stopped
        making progress on, and ignored the cancel of. *quiet_since*: when
        the turn that gave up on it last heard from Hermes (default now)."""
        _retrieve_when_done(prompt)  # its answer goes to no turn
        self.kept.add(prompt)
        prompt.add_done_callback(self.kept.discard)
        held = self.unfinished.get(session_id)
        if held is not None and held is not prompt and not held.done():
            prompt = _when_both_done(held, prompt)
        else:
            self.patient.discard(session_id)
        self.unfinished[session_id] = prompt
        if patient:
            self.patient.add(session_id)
        quiet_since = time.monotonic() if quiet_since is None else quiet_since
        self.heard_on[session_id] = max(self.heard_on.get(session_id, 0.0), quiet_since)

        def forget(_):
            if self.unfinished.get(session_id) is prompt:
                del self.unfinished[session_id]
                self.patient.discard(session_id)

        prompt.add_done_callback(forget)

    def holds(self, prompt: asyncio.Future) -> bool:
        """Whether *prompt* is held as unfinished (keep_unfinished)."""
        return prompt in self.kept

    def waits_patiently(self, session_id: str) -> bool:
        """Whether the session's unfinished prompt, if any, is waited on as
        long as Hermes works on it (keep_unfinished's *patient*)."""
        return session_id in self.patient and session_id in self.unfinished

    async def wait_for_unfinished(self, session_id: str, stop: asyncio.Future | None = None) -> None:
        """Wait until Hermes answers the session's unfinished prompt, if any,
        or until *stop* (the waiting turn's Stop) is done.

        One a Stop ended here is no session setup (F4, round 16): stopped in
        the middle of a long tool call, it can take as long to end as the
        call does, and the message that interrupted it waits for that. It is
        waited on as long as a turn would wait on it with a tool call running
        (_idle_limit_s): until Hermes has sent nothing on the session for its
        gateway limit, a run's longest. The session is then let go of, and
        this raises UnfinishedPromptStalled: Hermes's silence on one session
        proves no hang (others may be busy).

        One Hermes stopped making progress on, and ignored the cancel of, is
        bounded like session setup: TimeoutError, and the next turn waits for
        it again. Hermes's silence meanwhile may prove it hung (see
        _run_chat_turn_serialized)."""
        while True:
            prompt = self.unfinished.get(session_id)
            if prompt is None or prompt.done() or (stop is not None and stop.done()):
                return
            watched = {prompt} if stop is None else {prompt, stop}
            if not self.waits_patiently(session_id):
                await asyncio.wait(watched, timeout=SESSION_SETUP_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
                if not prompt.done() and not (stop is not None and stop.done()):
                    raise asyncio.TimeoutError("Hermes still runs the prompt of this session's last turn")
                continue
            limit = max(PROMPT_TIMEOUT_S, hermes_gateway_timeout_s())
            wait = self.heard_on.setdefault(session_id, time.monotonic()) + limit - time.monotonic()
            if wait <= 0:
                del self.unfinished[session_id]
                self.patient.discard(session_id)
                raise UnfinishedPromptStalled()
            await asyncio.wait(watched, timeout=min(wait, PROMPT_TIMEOUT_S), return_when=asyncio.FIRST_COMPLETED)

    def _heard(self, session_id: str) -> None:
        self.last_heard = self.heard_on[session_id] = time.monotonic()

    def _keep_session_state(self, session_id: str, update) -> dict | None:
        """Keep the session's latest edit mode or context usage, if *update*
        is one (it may come between turns); its event, else None."""
        if getattr(update, "session_update", "") not in _SESSION_STATE_KINDS:
            return None
        event = serialize_acp_update(update)
        if event is not None:
            self.session_state.setdefault(session_id, {})[event["event"]] = event["data"]
        return event

    def _may_own(self, session_id: str) -> bool:
        """Whether a turn on *session_id* that no dashboard turn sent can be
        followed as an owner turn: this child holds the session, and no
        dashboard turn uses it (one setting it up gets the history its resume
        replays, one finishing its last chunks), nor a prompt one gave up on,
        nor anything else holding the session's turn lock (a /branch that
        resumes it, F1 round 16)."""
        entry = self.loaded.get(session_id)
        if entry is None or session_id in self.unfinished:
            return False
        keys = {session_id, entry[1]}
        if any(_session_turn_locks.get(key) is not None for key in keys):
            return False
        return not _dashboard_turn_on(keys)

    def _owner_turn_for(self, session_id: str, update=None, asking: bool = False) -> dict | None:
        """The owner turn followed on *session_id*, started now if Hermes runs
        a turn there no dashboard turn sent (*update* is its text, reasoning,
        a tool call or its todo list, or Hermes is *asking* the user), else
        None."""
        owner = self.owner_turns.get(session_id)
        if owner is not None:
            return owner
        if asking:
            starts = True
        else:
            kind = getattr(update, "session_update", "")
            starts = kind in _OWNER_TURN_KINDS and (
                kind != "agent_message_chunk" or bool(getattr(update, "message_id", None))
            )
        if not starts or not self._may_own(session_id):
            return None
        return _start_owner_turn(self, session_id)

    def end_owner_turn(self, session_id: str, reason: str) -> None:
        """Stop following the owner turn on *session_id*, if one is followed."""
        owner = self.owner_turns.get(session_id)
        if owner is not None:
            _end_owner_turn(self, owner, reason)

    def end_owner_turns(self, reason: str) -> None:
        for owner in list(self.owner_turns.values()):
            _end_owner_turn(self, owner, reason)

    async def session_update(self, session_id, update, **kwargs):
        self._heard(session_id)
        state_event = self._keep_session_state(session_id, update)
        job = self.active.get(session_id)
        expecting = bool(self.expected_acks.get(session_id))
        if job is None and not expecting:
            # A turn Hermes runs that no dashboard turn sent (B13); else history
            # replay or bookkeeping updates — not a turn's output.
            job = self._owner_turn_for(session_id, update)
            if job is None:
                return
        event = state_event or serialize_acp_update(update)
        message_id = event.pop("message_id", None) if event is not None else None
        if message_id:
            self.message_ids_seen = True
        # A message chunk without a messageId: Hermes's own words, never the
        # model's (gateway_reply.py _chunk gives a turn's text its id).
        own_words = event is not None and event["event"] == "message" and not message_id
        # Hermes sends its answer to a /steer as one chunk of its own: only
        # such a chunk, of exactly the expected text, is taken out of the turn.
        if expecting and own_words and self._take_ack(session_id, event["data"]):
            return  # Hermes's answer to a /steer, not the running turn's text
        if job is None:
            return
        job["last_activity"] = self.last_heard
        if getattr(update, "session_update", "") in _SESSION_STATE_KINDS:
            # About the session (its edit mode, its context): no sign that
            # Hermes has started the turn, nor any of the turn's output.
            if event is not None and event["event"] in SESSION_STATE_EVENTS:
                job["events"].append(event)
                job["wakeup"].set()
            return
        if event is None:
            return

        if event["event"] == "thought":
            # The model's reasoning, live: kept up to MAX_THOUGHT_CHARS.
            kept = job.get("thought_chars", 0)
            if kept >= MAX_THOUGHT_CHARS:
                return
            event["data"] = event["data"][:MAX_THOUGHT_CHARS - kept]
            job["thought_chars"] = kept + len(event["data"])
        elif event["event"] == "plan":
            job["plan_updates"] = job.get("plan_updates", 0) + 1
            if job["plan_updates"] > MAX_PLAN_UPDATES:
                return
        elif event["event"] == "message":
            text = event["data"]
            if own_words and _is_command_job(job) and not job.get("model_output"):
                # A Hermes command's answer (/context, /version, ...).
                job["hermes_reply"] = True
                job["chunks"].append(text)
            elif own_words and self.message_ids_seen:
                # A notice during a turn (tools changed, a model pick
                # deferred): the timeline's, never the answer's.
                event = _notice_event(text)
                if event is None:
                    return
            else:
                if job.pop("hermes_reply", False):
                    # The command answered, then a turn of the model followed
                    # (/plan, /retry, ...): that answer was its notice.
                    notice = _notice_event("".join(job["chunks"][job.get("reply_start", 0):]))
                    job["reply_start"] = len(job["chunks"])
                    if notice is not None:
                        # chat.js has streamed it already as the run's text.
                        notice["data"]["streamed"] = True
                        job["events"].append(notice)
                job["model_output"] = True
                job["chunks"].append(text)
        elif event["event"] == "tool_start":
            tool_id = event["data"]["id"]
            job.setdefault("tool_ids", set()).add(tool_id)
            job["model_output"] = True
            # A command's answer before the call is narration like the model's.
            render = render_hermes_markdown if job.pop("hermes_reply", False) else render_chat_markdown
            # A call can start already over (Hermes reports some, like a todo
            # update, only once done). Only one that runs gets the gateway limit.
            if event["data"]["status"] not in TOOL_ENDED_STATUSES:
                job["tool_started"][tool_id] = time.monotonic()
            # Text before a tool call is narration ("Let me check…"), which
            # chat.js puts on the timeline: the final response is only what
            # follows the last call, as in the session's saved history. The
            # note goes with the call, rendered as the saved turn renders it.
            narration = "".join(job["chunks"][job.get("reply_start", 0):]).strip()
            if narration:
                event["data"]["note_html"] = render(narration)
            job["reply_start"] = len(job["chunks"])
        elif event["event"] == "tool_update":
            tool_id = event["data"]["id"]
            if tool_id not in job.get("tool_ids", ()):
                # Not a call of this turn: Hermes closes each approval card it
                # asked for (perm-check-N, edit-approval-N, clarify-...) with
                # an update of its own (gateway_reply.py _close_card), which
                # would be a blank row.
                return
            if event["data"].get("status") in TOOL_ENDED_STATUSES:
                started = job["tool_started"].pop(tool_id, None)
            else:
                started = job["tool_started"].get(tool_id)
            if started is not None:
                event["data"]["elapsed_ms"] = max(
                    0, round((time.monotonic() - started) * 1000)
                )

        if event["event"] != "notice":
            # Hermes has the turn under way: a /steer now reaches it
            # (steer_running_turn), and a Board card it was given is Sent
            # (card_send._taken). A notice says nothing of either.
            job["heard"] = True
        job["events"].append(event)
        job["wakeup"].set()

    async def request_permission(self, options, session_id, tool_call, **kwargs):
        from app.services.chat_permissions import is_clarify_card, permission_broker

        self._heard(session_id)
        # A turn Hermes runs on its own asks too (B13): its owner turn shows it.
        job = self.active.get(session_id) or self._owner_turn_for(session_id, asking=True)
        if job is None and is_clarify_card(tool_call):
            # Nobody here to ask: no answer (see create_elicitation), where
            # "cancelled" would answer Hermes's question with Skip.
            from acp import RequestError

            raise RequestError.internal_error({"details": "no_viewer"})
        if job is not None:
            job["heard"] = True
        # While the card waits on the user, the turn it shows in (it may move
        # to another, permission_broker.move_job) counts it in its
        # approvals_pending: its idle clock stops until the card is answered.
        return await permission_broker.request(
            session_id,
            job,
            tool_call,
            options,
        )

    async def create_elicitation(self, params):
        """Hermes's clarify question as a form (`elicitation/create`, see
        acp_adapter/elicitation.py): asked in the turn that runs on its
        session, as approvals are, and answered the way Hermes reads it
        (chat_permissions request_question).

        With no turn here to ask in, it gets no answer (an error, which
        Hermes takes as this viewer having left): the question stays for its
        other apps. A "cancel" would have been the user's Skip."""
        from acp import RequestError
        from app.services.chat_permissions import permission_broker

        session_id = str((params or {}).get("sessionId") or "") if isinstance(params, dict) else ""
        self._heard(session_id)
        job = self.active.get(session_id) or self._owner_turn_for(session_id, asking=True)
        if job is not None:
            job["heard"] = True
        answer = await permission_broker.request_question(job, params)
        if answer is None:
            raise RequestError.internal_error({"details": "no_viewer"})
        return answer

    def on_connect(self, conn):
        pass


class HermesExited(ConnectionError):
    """The `hermes acp` child is gone before it answered: it crashed, was
    killed (the OOM killer, `hermes update`), quit, or was stopped as hung."""

    def __init__(self):
        super().__init__("Hermes exited before it answered")


def _receive_task(conn) -> asyncio.Task | None:
    """acp 0.9.0's receive loop for *conn*: it ends when Hermes's output does,
    when the child exits (_end_receive_when_hermes_exits), or when the
    connection is closed. The library keeps it private; None without it."""
    return getattr(getattr(conn, "_conn", None), "_recv_task", None)


async def _end_receive_when_hermes_exits(receive: asyncio.Task, process) -> None:
    """End the receive loop once the child exits, as EOF on its output would.

    A process that a tool started in the background inherits the child's
    stdout and keeps it open after the child dies, so the loop sees no EOF,
    and process.wait() waits for that output to close too. asyncio sets
    returncode at once but tells no one, so poll it.
    """
    while process.returncode is None and not receive.done():
        await asyncio.wait({receive}, timeout=HERMES_EXIT_POLL_S)
    # The loop still reads what the child wrote before it exited: a reply sent
    # just before a clean exit counts.
    await asyncio.wait({receive}, timeout=HERMES_EXIT_POLL_S)
    receive.cancel()  # the loop just returns, as when the connection closes


def _fail_requests_when_hermes_exits(conn, process) -> None:
    """Fail every request in flight on *conn* as soon as its receive loop ends.

    acp 0.9.0 rejects pending requests when that loop fails or the connection
    is closed, but at EOF the loop just returns, and a child that exits while
    something else holds its stdout ends nothing at all. A request in flight
    when the child died was then never answered: the turn stayed WORKING until
    its timeout (5 min for a prompt, 45 s for the handshake or session setup),
    and its session answered every send with 409 meanwhile.
    """
    receive = _receive_task(conn)
    if receive is not None:
        receive.add_done_callback(
            lambda _: conn._conn._state.reject_all_outgoing(HermesExited())
        )
        # Run by the connection, which keeps it for as long as it is open.
        conn._conn._tasks.create(
            _end_receive_when_hermes_exits(receive, process),
            name="hermes-os.acp.exit-watch",
        )


class _AcpBridge:
    """Owns the persistent `hermes acp` subprocess and its JSON-RPC connection."""

    def __init__(self):
        self.client = _DashboardACPClient()
        self.client.bridge = self
        self.conn = None
        self.process = None
        self._cm = None
        # The installed Hermes (installed_hermes) when the child started: it
        # runs that code for as long as it lives. None if unknown.
        self.hermes = None

    @property
    def alive(self) -> bool:
        """A child that finished its handshake and can still answer."""
        if (
            self.conn is None
            or self.process is None
            or self.process.returncode is not None
        ):
            return False
        # The receive loop can die while the child keeps running (a transport
        # error rejects every pending request and ends the loop). Such a
        # connection never answers again, so it must not be reused. acp 0.9.0
        # exposes the loop only as a private task; without it, trust the child.
        receive_task = _receive_task(self.conn)
        return receive_task is None or not receive_task.done()

    def in_use(self) -> bool:
        """True while a turn uses the child (from session setup until it ends,
        approvals included), or it still runs a prompt a turn gave up on."""
        return bool(self.client.unfinished) or any(
            job.get("conn") is self.conn and not job.get("done")
            for job in _jobs.values()
        )

    async def close_if_outdated(self):
        """Close the child if Hermes was updated since it started and no turn
        uses it; the next ensure_started then spawns the updated Hermes.

        The child keeps running the code it started with. Chat used to run
        the old Hermes until the dashboard restarted, while the Version card
        showed the new one. The installed version is read through the card's
        5-minute cache, so this rarely waits on `hermes --version`.

        Called by _get_bridge, under its lock: no turn can take the child
        meanwhile, as turns take it only from _get_bridge.
        """
        if not self.alive or self.hermes is None or self.in_use():
            return
        installed = await asyncio.to_thread(installed_hermes)
        if installed in (None, self.hermes) or not self.alive:
            return
        logger.info(
            "Hermes was updated since chat's ACP child started (%s, now %s): restarting it",
            self.hermes, installed,
        )
        await self._reset()

    async def ensure_started(self):
        if self.alive:
            return
        await self._reset()
        from acp import stdio

        # Read before the spawn: an update meanwhile makes the child newer
        # than recorded, never older, so at worst it restarts once more.
        hermes = await asyncio.to_thread(installed_hermes)
        cm = stdio.spawn_agent_process(
            self.client, HERMES_BIN, "acp",
            # The full environment, like every other Hermes call and the
            # gateway's Hermes: the acp library alone keeps only HOME, LOGNAME,
            # PATH, SHELL, TERM and USER, so `systemctl --user`
            # (XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS), git/ssh
            # (SSH_AUTH_SOCK) and LANG broke in chat.
            env={**os.environ, "HERMES_HOME": str(settings.hermes_home())},
            # stderr=None: the child inherits the dashboard's stderr, so its
            # logs land with the dashboard's own: in the journal under both
            # the prod unit (journalctl --user -u hermes-os-dashboard) and
            # staging (-u hermes-os-dashboard-staging). Hermes's ACP adapter
            # logs only to stderr; the library's default PIPE was never read,
            # so its buffer filled and the child blocked in write() while
            # still looking alive, wedging every turn.
            transport_kwargs={"limit": ACP_STREAM_LIMIT_BYTES, "stderr": None},
        )
        conn, process = await cm.__aenter__()
        # A child that dies mid-turn or mid-handshake fails its requests at once.
        _fail_requests_when_hermes_exits(conn, process)
        # Hermes asks its questions as forms only of a client that says it
        # renders them; this one does once it routes them.
        forms = _route_elicitation(conn, self.client)
        try:
            hello = await asyncio.wait_for(
                _initialize(conn, forms),
                timeout=ACP_INITIALIZE_TIMEOUT_S,
            )
        except BaseException:
            # A child that never finished the handshake is never used: close
            # it, and the next turn spawns a fresh one.
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)
            raise
        # Publish the child only once its handshake is done. Until then the
        # bridge is not alive, so the jobs view never reports a connection
        # that may not answer, and a reset that runs in the meantime (a turn
        # failing on the old child) finds nothing of this one to close.
        self._cm, self.conn, self.process, self.hermes = cm, conn, process, hermes
        # From its first turn on, a notice it sends before any text is no answer.
        self.client.message_ids_seen = _marks_message_ids(hello)

    async def _reset(self):
        # Swap, then close. Closing can take seconds (the child gets 2 s to
        # exit on stdin EOF before it is terminated), and meanwhile another
        # turn may spawn a fresh child. Clearing the fields only after the
        # close would drop that child's context manager, whose finalizer then
        # closes the new connection under the turn using it.
        cm, self._cm, self.conn, self.process = self._cm, None, None, None
        # Nothing of the closed child's sessions reaches the dashboard now.
        self.client.end_owner_turns("lost")
        self.client.session_state.clear()
        self.client.active.clear()
        # The closed child runs no prompt any more, and holds no session.
        self.client.unfinished.clear()
        self.client.kept.clear()
        self.client.patient.clear()
        self.client.heard_on.clear()
        self.client.loaded.clear()
        # Nor does it answer a /steer: a turn still waiting for one's answer
        # gives up on it in its turn (F8, round 16). Expected forever, it
        # kept its session from ever being followed again (session_update).
        self.client.expected_acks.clear()
        # The next child may be another Hermes.
        self.client.message_ids_seen = False
        if cm is not None:
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)


# The ACP request Hermes asks a form question with (acp_adapter/elicitation.py).
ELICITATION_METHOD = "elicitation/create"


def _route_elicitation(conn, client: _DashboardACPClient) -> bool:
    """Route Hermes's `elicitation/create` requests to *client*: acp 0.9.0's
    client router has no route for them. False if this acp can't take one
    (its router is private), and the client then doesn't offer forms."""
    router = getattr(getattr(conn, "_conn", None), "_handler", None)
    if not callable(getattr(router, "add_route", None)):
        return False
    from acp.router import Route

    router.add_route(Route(method=ELICITATION_METHOD, func=client.create_elicitation, kind="request"))
    return True


async def _initialize(conn, forms: bool):
    """The ACP handshake; with *forms*, saying the client renders form
    elicitations (clientCapabilities.elicitation.form), which Hermes reads
    from the raw request (acp 0.9.0's typed model drops the field)."""
    if not forms:
        return await conn.initialize(protocol_version=1)
    from acp.schema import ClientCapabilities, InitializeRequest, InitializeResponse
    from acp.utils import serialize_params

    params = serialize_params(InitializeRequest(protocol_version=1, client_capabilities=ClientCapabilities()))
    params.setdefault("clientCapabilities", {})["elicitation"] = {"form": {}}
    return InitializeResponse.model_validate(await conn._conn.send_request("initialize", params))


def _marks_message_ids(hello) -> bool:
    """Whether the Hermes that answered initialize gives a turn's text its
    message's id: v0.23 does (acp_adapter/events.py AssistantMessageIdAllocator).
    An older or unknown one is found out by its first chunk with one."""
    version = str(getattr(getattr(hello, "agent_info", None), "version", "") or "")
    found = re.match(r"v?(\d+)\.(\d+)", version)
    return bool(found) and (int(found[1]), int(found[2])) >= (0, 23)


async def _get_bridge() -> _AcpBridge:
    # The one `hermes acp` child is the local agent's: a mirror has no chat.
    require_local("Chat")
    global _bridge
    async with _get_bridge_lock():
        if _bridge is None:
            _bridge = _AcpBridge()
        await _bridge.close_if_outdated()
        await _bridge.ensure_started()
        return _bridge


def _compression_tip(resp) -> str:
    """The resumed session's compression tip, as Hermes reports it
    (sessionProvenance.currentHermesSessionId), or "".

    Its newest rows are stored there, under the id the session list shows
    for it, but Hermes neither takes prompts for it nor sends its updates
    there: those use the id the session was resumed with (M2/B1, round 12)."""
    meta = getattr(resp, "field_meta", None) or {}
    provenance = (meta.get("hermes") or {}).get("sessionProvenance") or {}
    tip = provenance.get("currentHermesSessionId")
    return tip if isinstance(tip, str) else ""


# How long a read of a session's compression tip from state.db is waited on.
TIP_READ_TIMEOUT_S = 5.0


def _newest_compression_tip(tip: str) -> str:
    """The newest tip of *tip*'s compression chain in state.db (*tip* itself
    if it has none), as Hermes resolves it (get_compression_tip); "" if
    state.db can't be read. Blocking."""
    from app.services.sessions import conversation_lineage

    try:
        return conversation_lineage(tip)[-1]
    except Exception:
        logger.debug("Could not read the compression tip of session %s", tip, exc_info=True)
        return ""


async def _refresh_compression_tip(client, conn, session_id: str) -> None:
    """Follow *session_id*'s compression tip forward, if *conn*'s child holds
    it: a compression (/compress, or Hermes's own as the context fills) puts
    the session's newest rows under a new tip, which the session list shows
    it by. The tip was learned only when the session was set up, so later
    turns, the dots and an owner turn's "finished" check kept the old one
    (F6, round 16). Never fails the turn."""
    entry = client.loaded.get(session_id)
    if entry is None or entry[0] is not conn:
        return
    try:
        tip = await asyncio.wait_for(asyncio.to_thread(_newest_compression_tip, entry[1]),
                                     timeout=TIP_READ_TIMEOUT_S)
    except Exception:
        return
    if tip and tip != entry[1] and client.loaded.get(session_id) == entry:
        logger.info("Chat session %s goes on at compression tip %s (was %s)", session_id, tip, entry[1])
        client.mark_loaded(conn, session_id, tip)
        # A turn already under way on it is listed by the new tip too.
        for job in list(_jobs.values()):
            if not job.get("done") and job.get("session_id") == session_id and job.get("conn") is conn:
                job["hermes_session_id"] = tip


# Background work a turn doesn't wait on (a reference keeps each task alive).
_background_tasks: set[asyncio.Task] = set()


def _refresh_compression_tip_soon(client, conn, session_id: str) -> None:
    """_refresh_compression_tip, without holding the turn up: the next turn
    may start meanwhile, and is listed by the new tip once it is read."""
    task = asyncio.get_running_loop().create_task(_refresh_compression_tip(client, conn, session_id))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _settle_session_updates(conn) -> None:
    """Wait until every session/update already read from Hermes has run.

    acp's Connection resolves a response inline in its receive loop, but queues
    each notification and runs it as a separate task. A turn awaiting
    resume_session/new_session/prompt can therefore resume before the updates
    Hermes sent ahead of that response reach session_update. Unless it waits
    here, the last chunks of a reply find no active job and are dropped, and the
    history that resume replays streams into the turn that registers next.
    """
    rpc = getattr(conn, "_conn", None)  # acp.connection.Connection (acp pinned)
    if rpc is None:
        return  # a connection that calls session_update inline queues nothing

    async def settled():
        await rpc._queue.join()  # every message read so far is handed to a task
        running = [
            task for task in rpc._tasks._tasks
            if task.get_name() == "acp.Dispatcher.notification"
        ]
        if running:
            await asyncio.wait(running)

    # Bounded like session setup: a wedged connection fails the turn, not hangs it.
    await asyncio.wait_for(settled(), timeout=SESSION_SETUP_TIMEOUT_S)


def hermes_gateway_timeout_s() -> float:
    """Hermes's `agent.gateway_timeout`, or DEFAULT_GATEWAY_TIMEOUT_S unless
    it is set to a positive number of seconds."""
    agent = load_config_yaml().get("agent")
    try:
        timeout = float(agent["gateway_timeout"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return DEFAULT_GATEWAY_TIMEOUT_S
    return timeout if timeout > 0 else DEFAULT_GATEWAY_TIMEOUT_S


# What Hermes does with a message sent while a turn runs, `display.busy_input_mode`
# (hermes_cli/config_defaults.py): stop the turn and run the message next
# ("interrupt", its default, also for a value it doesn't know), let the message
# wait until the turn ends ("queue"), or hand it to the running turn ("steer").
BUSY_INPUT_MODES = ("interrupt", "queue", "steer")
DEFAULT_BUSY_INPUT_MODE = "interrupt"


def hermes_busy_input_mode() -> str:
    """Hermes's `display.busy_input_mode`, read as its TUI gateway reads it
    (tui_gateway/server.py _load_busy_input_mode)."""
    display = load_config_yaml().get("display")
    mode = display.get("busy_input_mode") if isinstance(display, dict) else None
    mode = str(mode or "").strip().lower()
    return mode if mode in BUSY_INPUT_MODES else DEFAULT_BUSY_INPUT_MODE


def _idle_limit_s(job: dict) -> float:
    """How long the turn may go without progress now before it is cancelled."""
    if job.get("tool_started"):  # a tool call is still in progress
        return max(PROMPT_TIMEOUT_S, hermes_gateway_timeout_s())
    return PROMPT_TIMEOUT_S


class _TurnStalled(Exception):
    """A prompt went too long without progress (_idle_limit_s) and was cancelled."""

    def __init__(self, hung: bool, uncancelled: bool = False):
        super().__init__()
        # Hermes ignored the cancel, has sent nothing since, and no other turn
        # is waiting on it.
        self.hung = hung
        # It was not cancelled: a cancel would have reached a /steer Hermes
        # queued behind it instead (see _adopt_steer_prompt).
        self.uncancelled = uncancelled


class UnfinishedPromptStalled(Exception):
    """The session's unfinished prompt went as long without progress as a
    run may take (see _DashboardACPClient.wait_for_unfinished)."""


# Why a turn was stopped (request_stop): the user pressed its Stop or sent
# /stop ("user"), or a message sent meanwhile took its place ("interrupt",
# busy_input_mode). A prompt Hermes ended as cancelled with no Stop from here
# (a /stop from another Hermes app, say) was stopped by "hermes", and one that
# must not go out by the "dashboard" itself (_prompt_until_stalled).
STOP_REASONS = ("user", "interrupt")
# What a stopped prompt answers when Hermes never had it, or never confirmed
# the cancel (see _prompt_until_stalled).
_STOPPED_HERE = SimpleNamespace(stop_reason="cancelled")


def _stop_future(job: dict) -> asyncio.Future:
    """The future a Stop of *job* completes with its reason (request_stop).
    A turn's prompt waits on it beside Hermes's answer."""
    stop = job.get("stop")
    if stop is None:
        stop = job["stop"] = asyncio.get_running_loop().create_future()
    return stop


def _stop_requested(job: dict) -> str | None:
    """Why *job* was asked to stop, or None if it wasn't."""
    stop = job.get("stop")
    return stop.result() if stop is not None and stop.done() else None


async def _cancel_stopped_prompt(bridge, conn, job: dict, session_id: str, prompt) -> object:
    """End a prompt a Stop asked to end: cancel it on its own child and
    session, as a stall does, close the approvals still open (ACP has the
    client answer them "cancelled" once it sent the cancel), and give Hermes
    PROMPT_CANCEL_GRACE_S to confirm. A Stop is the user's: the turn ends
    stopped either way, and never counts as Hermes stalling or hanging."""
    from app.services.chat_permissions import permission_broker

    with contextlib.suppress(Exception):
        await asyncio.wait_for(conn.cancel(session_id=session_id), timeout=10)
    permission_broker.cancel_job(job, stopped=True)
    await asyncio.wait({prompt}, timeout=PROMPT_CANCEL_GRACE_S)
    return _settle_stop(bridge, job, session_id, prompt)


def _settle_stop(bridge, job: dict, session_id: str, prompt) -> object:
    """What a stopped prompt answers once its cancel is out: Hermes's answer
    (a reply that ended just as it was stopped, end_turn, is kept), or, while
    Hermes hasn't ended it, _STOPPED_HERE. Like a stalled prompt Hermes still
    runs, that one holds the session until Hermes answers it."""
    from app.services.chat_permissions import permission_broker

    permission_broker.cancel_job(job, stopped=True)
    confirmed = prompt.done()
    job["stop_outcome"] = "confirmed" if confirmed else "unconfirmed"
    logger.info(
        "Chat turn %s on session %s was stopped (%s)%s",
        job.get("job_id", ""), session_id, _stop_requested(job),
        "" if confirmed else "; Hermes hasn't confirmed the cancel yet",
    )
    if confirmed:
        return prompt.result()
    bridge.client.keep_unfinished(session_id, prompt, job.get("last_activity"), patient=True)
    return _STOPPED_HERE


def _other_turn_running(job: dict) -> bool:
    """True while a turn other than *job* runs. Every running turn waits on
    Hermes: for its session setup, an approval, or a long model call. Each can
    be quiet for good reason, so Hermes's silence does not prove it hung while
    one runs, and a respawn would fail that turn."""
    return any(
        other is not job and other.get("state") == "running" and not other.get("owner_turn")
        for other in _jobs.values()
    )


def _other_turn_explains_silence(job: dict, client: _DashboardACPClient) -> bool:
    """True while a turn other than *job* explains why Hermes said nothing for
    a whole session-setup window: it waits on its approval card (Hermes waits
    on the user), or it is not in its prompt (still in session setup, which
    times out in its turn and decides then). A turn quiet in its prompt does
    not: Hermes answers session setup however long a prompt runs. Deferring
    to one kept a hung child for that prompt's whole limit, 5 min or 30 min
    with a tool call running, and failed every new chat meanwhile. Nor does
    one waiting as long as Hermes works on a prompt stopped before it
    (wait_for_unfinished): it never decides."""
    return any(
        other is not job
        and other.get("state") == "running"
        and not other.get("owner_turn")
        and not other.get("awaiting_unfinished")
        and (
            other.get("approvals_pending")
            or client.active.get(other.get("session_id")) is not other
        )
        for other in _jobs.values()
    )


async def _prompt_until_stalled(bridge, conn, job: dict, session_id: str, prompt=None):
    """Run the job's prompt on *conn*; cancel it only once it stops making
    progress. *prompt* is a prompt already sent there (a /steer Hermes made
    the session's next prompt, see steer_running_turn): it is followed, not
    sent again.

    *conn* is the child the turn set its session up on. The bridge's may be a
    newer one by now (the turn's child died and another send respawned it),
    which never loaded the session and would refuse the prompt.

    A long tool run that keeps reporting, or one waiting on an approval, is
    never cut off, and a tool call that runs quietly gets Hermes's own gateway
    limit. A silent turn is cancelled on its own session: the child serves
    every session, so other turns keep running unless it is hung.

    A Stop (request_stop) cancels the prompt the same way, at once, and the
    turn then ends stopped, not stalled (see _cancel_stopped_prompt). One that
    came while the turn set up its session never sends the prompt.

    Hermes's cancel reaches only the session's newest prompt. While a /steer
    sent into the turn may have become that (it is on its way), a cancel
    waits for it to land; once it has (_adopt_steer_prompt marks the turn
    "stop_unreachable"), the turn is not cancelled at all (F2b, round 16).
    """
    from acp.schema import TextContentBlock

    stop = _stop_future(job)
    if prompt is None:
        if job.get("before_prompt") is not None:
            # A Board card's send writes down that Hermes may have it, before it may (card_send._about_to_prompt).
            # When it can't, it says why: the turn ends here, and a Retry would give Hermes the card unrecorded.
            why_not = await job["before_prompt"]()
            if why_not and not stop.done():
                stop.set_result("dashboard")
                job["stop_message"], job["retry"] = why_not, False
        if stop.done():
            job["stop_outcome"] = "before_prompt"
            return _STOPPED_HERE
        gone = _receive_task(conn)
        if gone is not None and gone.done():
            raise HermesExited()  # the child died before the prompt: nothing of it was sent
        # Hermes has the prompt from now on (see _stays_ahead_of_steer): what it said of the session before is
        # no sign of the turn.
        job["prompted"], job["heard"] = True, False
        prompt = asyncio.ensure_future(conn.prompt(
            prompt=[TextContentBlock(type="text", text=job["text_in"])],
            session_id=session_id,
        ))
    # Hermes exiting fails a prompt in flight (_fail_requests_when_hermes_exits),
    # but nothing ever answers one sent after its output ended, so watch the
    # receive loop too.
    receive = _receive_task(conn)
    try:
        while not prompt.done():
            if stop.done() and not job.get("stop_unreachable"):
                await _until_steers_land(job, prompt)
                if prompt.done():
                    return _settle_stop(bridge, job, session_id, prompt)
                if not job.get("stop_unreachable"):
                    return await _cancel_stopped_prompt(bridge, conn, job, session_id, prompt)
                continue
            if receive is not None and receive.done():
                raise HermesExited()
            if job.get("approvals_pending"):
                wait = PROMPT_TIMEOUT_S
            else:
                wait = job["last_activity"] + _idle_limit_s(job) - time.monotonic()
                if wait <= 0:
                    break
            # Look again at least every PROMPT_TIMEOUT_S: once a quiet tool
            # call ends, the turn's shorter limit applies again from then. A
            # Stop that can't reach the prompt goes out as soon as it can.
            watched = {prompt, job["stop_unreachable"] if stop.done() else stop}
            if receive is not None:
                watched.add(receive)
            await asyncio.wait(
                watched,
                timeout=min(wait, PROMPT_TIMEOUT_S),
                return_when=asyncio.FIRST_COMPLETED,
            )
        if not prompt.done():
            await _until_steers_land(job, prompt)
        if not prompt.done() and job.get("stop_unreachable"):
            # Its cancel would reach the /steer Hermes queued behind it: the
            # turn gives up on the prompt, which Hermes still runs.
            bridge.client.keep_unfinished(session_id, prompt, job["last_activity"])
            raise _TurnStalled(hung=False, uncancelled=True)
        if not prompt.done():
            cancelled_at = time.monotonic()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    conn.cancel(session_id=session_id), timeout=10
                )
            await asyncio.wait({prompt}, timeout=PROMPT_CANCEL_GRACE_S)
            if stop.done():
                # A Stop came while the stall's cancel was out: the user ended
                # this turn, and Hermes's silence since proves nothing.
                return _settle_stop(bridge, job, session_id, prompt)
            if not prompt.done():
                # Hermes ignored the cancel. Silence since proves it hung only
                # if no other turn is waiting on it (_other_turn_running). If
                # Hermes is hung, that turn stalls or times out in its turn,
                # and the last one to do so respawns it. So does a session
                # setup that times out in silence meanwhile, unless another
                # turn explains it (_other_turn_explains_silence).
                silent = bridge.client.last_heard < cancelled_at
                hung = silent and not _other_turn_running(job)
                if not hung:
                    # The child is kept, and may still finish this prompt.
                    bridge.client.keep_unfinished(session_id, prompt, job["last_activity"])
                raise _TurnStalled(hung=hung)
            if getattr(prompt.result(), "stop_reason", None) == "cancelled":
                raise _TurnStalled(hung=False)
            # Otherwise it finished just as it was cancelled: keep the reply.
        return prompt.result()
    finally:
        if not bridge.client.holds(prompt):
            prompt.cancel()


async def _run_chat_turn(job: dict) -> None:
    requested = str(job.get("requested_session_id") or "")
    # New turns cannot collide until ACP assigns their unique session id; from
    # then on they hold that id's lock too (see _run_chat_turn_serialized). An
    # existing session must never receive overlapping prompts: the ACP client
    # routes updates by session id and supports one active turn per session.
    session_key = requested or f"new:{id(job)}"
    # A /steer sent into the session's last turn may be Hermes's next prompt
    # by now: it runs, and is shown, before this turn (F3, round 16).
    await _wait_for_steers(job)
    async with _session_turn_lock(session_key):
        if job.get("done"):
            # Removed from its queue (_cancel_queued_job) after the turn ahead
            # had started it, while it waited above or for the lock: it sends
            # nothing (CB1, round 17). The turn behind it was its to start
            # once it ended, so it starts that one now, holding the lock as a
            # turn that ends does: no other turn runs on the session then.
            _start_next_queued_turn(requested, job.get("job_id", ""))
            return
        await _run_chat_turn_serialized(job)


async def _run_chat_turn_serialized(job: dict) -> None:
    bridge = None
    session_id = None
    job_id = job.get("job_id", "")
    requested = str(job.get("requested_session_id") or "")
    # Wall clock, comparable with state.db timestamps. The session's earlier
    # turns are over (its lock is held), so rows stored from now on are this
    # turn's: a reopened session leaves them to the turn's live replay.
    job["started_at"] = time.time()
    # Where the history of a reopened chat stops and this turn's stream takes
    # over (chat_session_history): nothing yet, as Hermes stores none of this
    # turn before it has the prompt; set once the session is resolved below.
    job["history_from"] = None

    # Ensure a per-session queue exists and track this job as the active slot.
    if requested:
        _session_queues.setdefault(requested, [])
        _emit_job_state(job, "running")

    # A /steer Hermes made this session's next prompt (steer_running_turn):
    # it was sent on the child where the session is loaded, and is followed
    # from there, never sent again.
    adopted_prompt = job.pop("adopted_prompt", None)
    # Whether this turn followed that prompt: one it gave up on before that
    # still runs in Hermes, and holds the session (F8, round 16).
    followed = False
    try:
        if adopted_prompt is not None:
            bridge, conn = job["bridge"], job["conn"]
        else:
            bridge = await _get_bridge()
            conn = bridge.conn
            # The child this turn uses until it ends (see _AcpBridge.in_use),
            # and its bridge, for a /steer sent into the turn.
            job["conn"] = conn
            job["bridge"] = bridge
        if requested:
            # A turn Hermes started itself on the session gives way: from now
            # on its updates are this turn's, once it has the session (B13).
            _take_over_owner_turn(bridge.client, job, requested)
        # Whether the turn prompts a session its child set up for an earlier
        # turn, without resuming it again.
        skipped_resume = False
        if adopted_prompt is not None:
            # Its session is the running turn's, already loaded on that child.
            session_id = job["session_id"]
            # Hermes runs it after the prompt a stopped turn left running, if
            # any: until that ends, the session's output is not this turn's (F2).
            await _wait_for_unfinished_adopted(bridge, conn, job, session_id, adopted_prompt)
        elif requested:
            # Hermes may still run the prompt of the session's last turn (one
            # stopped or stalled): this turn waits as long as Hermes works on
            # it, or until this turn is stopped itself (F4, round 16).
            stop = _stop_future(job)
            waited = requested in bridge.client.unfinished
            # A patient wait decides nothing about Hermes hanging when it ends
            # (see _other_turn_explains_silence).
            job["awaiting_unfinished"] = bridge.client.waits_patiently(requested)
            try:
                await bridge.client.wait_for_unfinished(requested, stop)
            finally:
                job.pop("awaiting_unfinished", None)
            if stop.done():
                # Stopped before Hermes had anything of it.
                job["stop_outcome"] = "before_prompt"
                job["stop_reason"] = "cancelled"
                return
            if waited and bridge.conn is not conn:
                # The child it waited on is gone (it was closed as hung, or
                # updated meanwhile): the turn goes to the one running now.
                bridge = await _get_bridge()
                conn = job["conn"] = bridge.conn
            skipped_resume = bridge.client.is_loaded(conn, requested)
            if skipped_resume:
                tip = bridge.client.loaded[requested][1]
                if tip != requested:
                    job["hermes_session_id"] = tip
            elif not await _resume_session(bridge, conn, job, requested):
                return
            # Prompted, and its updates routed, by the id it was resumed with.
            session_id = requested
        else:
            resp = await asyncio.wait_for(
                conn.new_session(cwd=str(Path.home())),
                timeout=SESSION_SETUP_TIMEOUT_S,
            )
            session_id = resp.session_id
            bridge.client.mark_loaded(conn, session_id, session_id)
            job["session_id"] = session_id
            # File edits as the user's approvals setting has them (M4).
            await _apply_edit_mode(bridge.client, conn, session_id, getattr(resp, "modes", None))
        job["session_id"] = session_id
        _mark_seen_quietly(session_id, job["started_at"])
        if job.get("hermes_session_id"):
            # The session list shows a compressed chat by its tip.
            _mark_seen_quietly(job["hermes_session_id"], job["started_at"])
        if not requested:
            # A new chat's session exists from now on, held by this turn: a
            # Retry of the chat's turn that failed before it got a session
            # can queue behind it.
            _session_queues.setdefault(session_id, [])
        resolved_meta = dict(job["events"][0]["data"])
        resolved_meta["session_id"] = session_id
        # The run is past "Connecting to Hermes…" (chat.js shows that until now).
        resolved_meta["session_resolved"] = True
        # How its session takes file edits, and how full its context is.
        resolved_meta.update(_session_meta(bridge.client, session_id))
        # When, in state.db's clock: a reply Hermes stores after this is the
        # turn's, even after the dashboard restarted (chat.js failRun). Taken
        # now, not at job["started_at"]: the final reply of the session's
        # earlier prompt, stored during the wait for it above, read as this
        # turn's, and the chat reopened without this turn's answer.
        resolved_meta["started_at"] = job["history_from"] = time.time()
        job["events"].append({"event": "run_meta", "data": resolved_meta})
        job["wakeup"].set()

        # A new chat only now knows which session it prompts; serialize on
        # that id like any turn that requested it, so no other turn can take
        # over its route.
        resolved_lock = (
            contextlib.nullcontext() if session_id == requested
            else _session_turn_lock(session_id)
        )
        async with resolved_lock:
            # Let the history replayed by resume run before this turn takes
            # the route, so none of it streams as this turn's output.
            await _settle_session_updates(conn)
            job["last_activity"] = time.monotonic()
            bridge.client.active[session_id] = job
            try:
                try:
                    followed = True
                    result = await _prompt_until_stalled(
                        bridge, conn, job, session_id, prompt=adopted_prompt
                    )
                except Exception as e:
                    if not (skipped_resume and failure_code(e) == "not_found"):
                        if turn_failure(e) is not None:
                            # Hermes answered: what it sent the turn ahead
                            # of that answer is still the turn's.
                            with contextlib.suppress(Exception):
                                await _settle_session_updates(conn)
                        raise
                    # The child let the session go since its last turn (its
                    # gateway reconnected, and couldn't attach it again).
                    # Hermes refuses such a prompt before it takes any of it:
                    # set the session up again, and send it once more.
                    logger.info(
                        "Hermes no longer held session %s for chat turn %s: resuming it",
                        session_id, job_id,
                    )
                    if bridge.client.active.get(session_id) is job:
                        bridge.client.active.pop(session_id, None)
                    bridge.client.forget_loaded(session_id)
                    if not await _resume_session(bridge, conn, job, session_id):
                        return
                    await _settle_session_updates(conn)
                    job["last_activity"] = time.monotonic()
                    bridge.client.active[session_id] = job
                    result = await _prompt_until_stalled(bridge, conn, job, session_id)
                # The reply's last chunks can still be queued behind the response.
                await _settle_session_updates(conn)
                # A compression during the turn (/compress, or Hermes's own)
                # moves the session's newest rows to a new tip (F6, round 16).
                _refresh_compression_tip_soon(bridge.client, conn, session_id)
                job["stop_reason"] = getattr(result, "stop_reason", "end_turn")
                job["usage"] = _turn_usage(result)
                if job["stop_reason"] == "refusal":
                    job["error"] = REFUSED_TURN_ERROR
                    logger.warning(
                        "Chat turn %s on session %s was refused by Hermes",
                        job_id, session_id,
                    )
            finally:
                # Never let an older/cancelled turn unregister a newer route.
                if bridge.client.active.get(session_id) is job:
                    bridge.client.active.pop(session_id, None)
    except UnfinishedPromptStalled:
        # Never sent: it can go now (the session was let go of). Hermes's
        # silence on one session proves no hang (see wait_for_unfinished).
        job["error"] = UNFINISHED_PROMPT_ERROR
        logger.warning(
            "Chat turn %s on session %s gave up waiting for the session's unfinished prompt",
            job_id, requested or session_id,
        )
    except _TurnStalled as stalled:
        # Only this session was cancelled; other turns keep the shared child.
        job["error"] = UNCANCELLED_STALL_ERROR if stalled.uncancelled else STALLED_TURN_ERROR
        logger.warning(
            "Chat turn %s on session %s made no progress for %ss and was %s%s",
            job_id, session_id, PROMPT_TIMEOUT_S,
            "given up on (a cancel would reach the /steer queued behind it)" if stalled.uncancelled else "cancelled",
            "; Hermes ignored the cancel, so its ACP child is closed" if stalled.hung else "",
        )
        if stalled.hung:
            # It ignored the cancel and has said nothing since: respawn it so
            # the next turn does not hang too.
            await bridge._reset()
    except asyncio.TimeoutError:
        job["error"] = "Hermes did not respond in time. Send the message again."
        # The traceback names the step that timed out: the ACP handshake,
        # session setup, the session's unfinished prompt, or the wait for the
        # session's updates.
        logger.warning(
            "Chat turn %s on session %s timed out waiting for Hermes",
            job_id, job.get("session_id") or "(new chat)", exc_info=True,
        )
        # A wedged-but-running child still looks alive; force a respawn so the
        # next turn does not hang at setup again. A child that other turns
        # heard from meanwhile is not wedged. Nor does its silence prove it
        # hung while another turn waits on an approval or is in session setup
        # too: that turn decides when it times out, and a respawn would fail
        # it. A turn merely quiet in its prompt keeps no hung child
        # (_other_turn_explains_silence).
        silent_since = time.monotonic() - SESSION_SETUP_TIMEOUT_S
        if (
            bridge is not None
            and bridge.client.last_heard < silent_since
            and not _other_turn_explains_silence(job, bridge.client)
        ):
            await bridge._reset()
    except Exception as e:
        failure = turn_failure(e, _job_command(job))
        if failure is not None:
            # Hermes turned the prompt down, or the turn failed there: said
            # in the dashboard's words (turn_failure).
            logger.warning(
                "Hermes failed chat turn %s on session %s (%s)",
                job_id, job.get("session_id") or "(new chat)", failure.code,
            )
            if failure.refuses_session and bridge is not None:
                bridge.client.forget_loaded(job.get("session_id") or requested)
            _apply_failure(job, failure, job.get("session_id") or requested)
            return
        # Do not forward raw ACP/transport exception text: it may contain tool
        # arguments, local paths, or credentials. The exception type gives the
        # dashboard a useful category without disclosing the exception body;
        # the text and traceback go to the server log only.
        job["error"] = f"{type(e).__name__}: ACP bridge failed while processing this turn."
        if isinstance(e, (BrokenPipeError, ConnectionResetError)):
            # The write to Hermes failed (acp's sender; a Hermes that exits after it fails the turn with
            # HermesExited): it never had the whole prompt, one line of JSON, so it runs nothing of it.
            job["error_code"] = "not_sent"
        logger.exception(
            "Chat turn %s on session %s failed",
            job_id, job.get("session_id") or "(new chat)",
        )
        # A transport-level failure usually means the child died — force a
        # respawn on the next turn rather than erroring forever.
        if bridge is not None and not bridge.alive:
            await bridge._reset()
    finally:
        from app.services.chat_permissions import permission_broker

        if adopted_prompt is not None and bridge is not None:
            # However the turn ended, it expects no more answer to its /steer,
            # and a prompt of it Hermes still runs holds the session (F8).
            _settle_steer_ack(job, session_id or job["session_id"])
            if not followed and not adopted_prompt.done():
                bridge.client.keep_unfinished(session_id or job["session_id"], adopted_prompt, patient=True)
            _retrieve_when_done(adopted_prompt)
        # Once the run is terminal, no late browser click may release a tool.
        permission_broker.cancel_job(job)

        # State: completed, stopped or failed
        if job.get("state") == "running":
            _emit_job_state(job, "failed" if job.get("error") else _ended_state(job))
        await _run_success_callback(job)
        _mark_done(job)
        job["wakeup"].set()

        # Dequeue next waiting job for this session (FIFO).
        _start_next_queued_turn(requested or session_id, job_id)


def _start_next_queued_turn(queue_key: str | None, job_id: str) -> None:
    """Start the turn waiting next in *queue_key*'s queue (FIFO), now that
    the turn *job_id* is over, or drop the queue once none waits. Called by
    that turn while it holds the session's turn lock: at its end, or in
    place of running when it was removed from the queue after it had been
    started (see _run_chat_turn)."""
    queue = _session_queues.get(queue_key) if queue_key else None
    if queue is None:
        return
    # Remove this job from head if it's still there (normal case), and any
    # turn ahead that is over: one removed from the queue while it waited
    # must not hold up the turns behind it.
    if queue and queue[0] == job_id:
        queue.pop(0)
    while queue and (_jobs.get(queue[0]) or {"done": True}).get("done"):
        queue.pop(0)
    # Start the next waiting job. It stays at the head, "waiting", until it
    # holds the session lock: start it only if no finishing turn has already
    # (it gets a task once started).
    next_id = queue[0] if queue else None
    if next_id:
        next_job = _jobs.get(next_id)
        if (next_job and next_job.get("state") == "waiting"
                and next_job.get("task") is None):
            next_job["task"] = asyncio.get_running_loop().create_task(
                _run_chat_turn(next_job)
            )
    else:
        # No more jobs — clean up the session slot so a later enqueue is
        # rejected rather than accepted into a dead slot.
        _session_queues.pop(queue_key, None)


def _settle_steer_ack(job: dict, session_id: str) -> None:
    """A /steer turn adopted from Hermes's queue (_adopt_steer_prompt) stops
    expecting Hermes's answer to the steer. Had that answer come after all
    (Hermes was only slow), it is the turn's reply."""
    ack = job.pop("steer_ack", None)
    if ack is None:
        return
    job["bridge"].client.drop_ack(session_id, ack)
    if ack.done() and not ack.cancelled():
        if not "".join(job["chunks"]).strip():
            # Hermes's own words, like a command's answer.
            job["chunks"].append(ack.result())
            job["hermes_reply"] = True
    else:
        ack.cancel()


# How a card ends that lets the turn do what was asked: an approval allowed, or
# a question from Hermes answered, or skipped by the user (Hermes goes on with
# its own judgement then).
_CARD_OK_STATES = frozenset({"allowed", "answered", "skipped"})


def _turned_down_a_tool(job: dict) -> bool:
    """True if a tool approval the turn asked for was not allowed (rejected,
    expired, or still open when the run ended), or a question it asked got no
    answer (see permission_broker)."""
    events = job.get("events") or []
    asked = {e["data"]["id"] for e in events if e["event"] == "permission_request"}
    allowed = {
        e["data"]["id"] for e in events
        if e["event"] == "permission_resolved" and e["data"].get("state") in _CARD_OK_STATES
    }
    return not asked <= allowed


async def _run_success_callback(job: dict) -> None:
    """Run the job's on_success callback (see on_turn_success) if prompt()
    returned without error. It runs before the job reports done, so whatever
    it records is in place by the time the browser shows the finished turn."""
    callback = job.get("on_success")
    # A cancelled task never sets stop_reason.
    if callback is None or job.get("error") or job.get("stop_reason") in (None, "cancelled"):
        return
    # Hermes ends a turn normally when a tool it needed was turned down ("Okay,
    # I won't restart the gateway"), but the turn did not do what was asked.
    if _turned_down_a_tool(job):
        return
    try:
        await asyncio.to_thread(callback)
    except Exception as exc:
        # Bookkeeping only: it must never turn a finished run into a failure.
        logger.warning("Chat turn on_success callback raised %s", type(exc).__name__)


def _mark_done(job: dict) -> None:
    """Mark *job* done, and start its JOB_TTL_S from now."""
    job["finished_at"] = time.time()  # the clock Hermes stores its replies by
    job["finished"] = time.monotonic()
    job["done"] = True


def _prune_jobs() -> None:
    # Only a finished job can expire: a running or queued one is still in use.
    # Count from when it finished (_mark_done), not when it started: a turn has
    # no total time limit, so a long run that just failed must stay retryable.
    cutoff = time.monotonic() - JOB_TTL_S
    for job_id in [
        j for j, job in _jobs.items()
        if job.get("done") and job.get("finished", cutoff) < cutoff
    ]:
        _jobs.pop(job_id, None)


# ---- Turns Hermes started itself (B13) ---------------------------------------


def _dashboard_turn_on(session_keys: set[str]) -> bool:
    """Whether a turn sent from here (not an owner turn) that isn't over yet
    runs or waits on any of *session_keys*."""
    return any(
        not job.get("done") and not job.get("owner_turn")
        and session_keys & {job.get("requested_session_id"), job.get("session_id"), job.get("hermes_session_id")}
        for job in _jobs.values()
    )


def _start_owner_turn(client: _DashboardACPClient, session_id: str) -> dict:
    """Follow a turn Hermes runs on *session_id* that no dashboard turn sent
    (a /goal or /loop continuation, a heartbeat, a steer's follow-up, a
    prompt queued in Hermes) as a job of its own: it streams like a sent
    turn, the chat shows it as started by Hermes (owner_turn_jobs), and the
    session's dots say it runs (session_run_states). It ends once Hermes has
    stored its reply, when it went quiet, or when a dashboard turn takes the
    session over (_follow_owner_turn, end_owner_turn); Stop and Retry are not
    the dashboard's to offer for it."""
    conn, tip = client.loaded[session_id]
    job = _job_record("", session_id, OWNER_TURN_TEXT, False, "", "running")
    job["owner_turn"] = True
    if tip != session_id:
        job["hermes_session_id"] = tip
    job["conn"], job["bridge"] = conn, client.bridge
    job["started_at"] = job["history_from"] = time.time()
    job["last_activity"] = time.monotonic()
    job["heard"] = True
    meta = dict(job["events"][0]["data"])
    meta.update(session_id=session_id, session_resolved=True, started_at=job["started_at"], owner_turn=True)
    meta.update(_session_meta(client, session_id))
    job["events"].append({"event": "run_meta", "data": meta})
    _jobs[job["job_id"]] = job
    client.owner_turns[session_id] = job
    _prune_owner_turns({session_id, tip})
    job["task"] = asyncio.get_running_loop().create_task(_follow_owner_turn(client, job))
    logger.info("Following a turn Hermes started itself on chat session %s (job %s)", session_id, job["job_id"])
    return job


def _take_over_owner_turn(client: _DashboardACPClient, job: dict, session_id: str) -> None:
    """*job*, a turn sent from here, takes *session_id* over from the owner
    turn followed there, if any (B13). Hermes runs it after that turn, and
    still waits on the cards it asked in it: they move to *job*, where they
    can be answered and stop its idle clock, and *job* takes no /steer
    (steer_running_turn) while Hermes may not have started it (F7, F2b,
    round 16)."""
    from app.services.chat_permissions import permission_broker

    owner = client.owner_turns.get(session_id)
    if owner is None:
        return
    permission_broker.move_job(owner, job)
    job["after_owner_turn"] = True
    client.end_owner_turn(session_id, "handed_over")


def _owner_turn_finished(session_id: str, since: float) -> bool:
    """Whether Hermes has stored the reply that ends a turn in *session_id*
    since *since* (state.db's clock)."""
    from app.services.chat_reads import finished_since

    return finished_since(session_id, since)


async def _follow_owner_turn(client: _DashboardACPClient, job: dict) -> None:
    """End the owner turn *job* once it is over (see OWNER_TURN_QUIET_S):
    never while it waits on the user."""
    checked_at = 0.0
    try:
        while not job.get("done"):
            await asyncio.sleep(OWNER_TURN_POLL_S)
            if job.get("done") or job.get("approvals_pending"):
                continue
            now = time.monotonic()
            quiet = now - job["last_activity"]
            limit = max(OWNER_TURN_IDLE_S, hermes_gateway_timeout_s()) if job["tool_started"] else OWNER_TURN_IDLE_S
            if quiet >= limit:
                _end_owner_turn(client, job, "idle")
                return
            if (quiet < OWNER_TURN_QUIET_S or job["tool_started"]
                    or (checked_at > job["last_activity"] and now - checked_at < OWNER_TURN_RECHECK_S)):
                continue
            checked_at = now
            # Hermes stores the reply at the session's compression tip, which
            # a compression during the turn moves (F6, round 16).
            await _refresh_compression_tip(client, job["conn"], job["session_id"])
            entry = client.loaded.get(job["session_id"])
            if entry is not None and entry[0] is job["conn"] and entry[1] != job["session_id"]:
                job["hermes_session_id"] = entry[1]
            store_id = job.get("hermes_session_id") or job["session_id"]
            finished = await asyncio.to_thread(_owner_turn_finished, store_id, job["started_at"])
            # Unless Hermes went on meanwhile.
            if finished and job["last_activity"] <= checked_at and not job.get("approvals_pending"):
                _end_owner_turn(client, job, "finished")
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Following owner turn %s failed", job.get("job_id", ""))
        _end_owner_turn(client, job, "lost")


def _end_owner_turn(client: _DashboardACPClient, job: dict, reason: str) -> None:
    """Stop following the owner turn *job*, for *reason*: "finished" (Hermes
    stored its reply), "idle", "handed_over" (a dashboard turn takes its
    session) or "lost" (the child is gone). Its stream then ends as a
    completed turn, saying why when it wasn't over."""
    from app.services.chat_permissions import permission_broker

    if job.get("done"):
        return
    if client.owner_turns.get(job["session_id"]) is job:
        del client.owner_turns[job["session_id"]]
    job["owner_end"] = reason
    # A card still open closes: Hermes gets no answer for an approval, and
    # Skip for a question (the user wrote instead of answering, as Hermes's
    # own apps take it). A dashboard turn that takes the session over took
    # its approvals first (_take_over_owner_turn).
    permission_broker.cancel_job(job)
    note = _notice_event(OWNER_TURN_END_NOTES.get(reason, ""))
    if note is not None:
        job["events"].append(note)
    _emit_job_state(job, "completed")
    _mark_done(job)
    job["wakeup"].set()
    task = job.get("task")
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    logger.info("Owner turn %s on chat session %s ended (%s)", job["job_id"], job["session_id"], reason)


def _prune_owner_turns(session_keys: set[str]) -> None:
    """Keep only the newest MAX_OWNER_TURNS_KEPT ended owner turns of a session."""
    ended = sorted(
        (j for j in _jobs.values()
         if j.get("owner_turn") and j.get("done")
         and session_keys & {j.get("session_id"), j.get("hermes_session_id")}),
        key=lambda j: j.get("finished", 0.0),
    )
    for job in ended[:-MAX_OWNER_TURNS_KEPT] if len(ended) > MAX_OWNER_TURNS_KEPT else []:
        _jobs.pop(job["job_id"], None)


def owner_turn_jobs(session_key: str) -> list[dict]:
    """The owner turns of *session_key* the chat open on it shows (B13): the
    one running, and those that ended in the last OWNER_TURN_ANNOUNCE_S, in
    the order they started. Call it on the event loop."""
    if not session_key:
        return []
    recent = time.monotonic() - OWNER_TURN_ANNOUNCE_S
    return sorted(
        (j for j in list(_jobs.values())
         if j.get("owner_turn") and session_key in (j.get("session_id"), j.get("hermes_session_id"))
         and (not j.get("done") or j.get("finished", 0.0) >= recent)),
        key=lambda j: j["started_at"],
    )


def running_owner_job(session_key: str) -> dict | None:
    """The owner turn running on *session_key*, if any."""
    return next((j for j in owner_turn_jobs(session_key) if not j.get("done")), None)


def ended_owner_jobs(session_key: str) -> list[dict]:
    """The owner turns of *session_key* that are over (their history is in
    state.db), kept as long as the job table keeps them."""
    if not session_key:
        return []
    return [
        j for j in list(_jobs.values())
        if j.get("owner_turn") and j.get("done")
        and session_key in (j.get("session_id"), j.get("hermes_session_id"))
    ]


# ---- File edits: the session's edit approval mode (M4) -----------------------

# How Hermes v0.23's ACP adapter takes file edits (acp_adapter/modes.py): it
# creates every editor session in "default", which asks before each edit, the
# only Hermes surface that gates edits at all (acp_adapter/edit_approval.py:
# CLI, TUI, gateway and Desktop turns edit unasked). Web chat's unattended
# turns (a Daily Overview hand-off, a project flow) then blocked on a card that
# expired (M4, round 12). A new chat's session takes the mode that matches the
# user's own approvals setting (`approvals.mode`, Hermes's default "smart"):
# "manual" keeps Default; "smart" is Accept Edits (workspace and temp-dir edits
# run unasked; the workspace is the session's cwd, $HOME here; .env files, SSH
# keys and anything in .git or .ssh still ask); "off" (no approvals) is Don't
# Ask, which still asks for those. A chat continued from elsewhere keeps its
# mode, and the run panel shows each session's (EDITS).
EDIT_MODE_FOR_APPROVALS = {"manual": "default", "smart": "accept_edits", "off": "dont_ask"}
SET_EDIT_MODE_TIMEOUT_S = 10


def hermes_approvals_mode() -> str:
    """Hermes's `approvals.mode`, read as tools/approval_context.py reads it:
    YAML's bare `off` is False, and an unknown value is "manual". Unset, it
    is Hermes's default, "smart" (hermes_cli/config_defaults.py)."""
    approvals = load_config_yaml().get("approvals")
    mode = approvals.get("mode", "smart") if isinstance(approvals, dict) else "smart"
    if isinstance(mode, bool):
        return "off" if mode is False else "manual"
    mode = str(mode).strip().lower() if isinstance(mode, str) else ""
    return mode if mode in EDIT_MODE_FOR_APPROVALS else "manual"


def dashboard_edit_mode() -> str:
    """The edit approval mode a new chat's session gets (see above)."""
    return EDIT_MODE_FOR_APPROVALS[hermes_approvals_mode()]


def _keep_edit_mode(client: _DashboardACPClient, session_id: str, mode: str) -> None:
    from app.services.chat_events import edit_mode_event

    if mode:
        client.session_state.setdefault(session_id, {})["edit_mode"] = edit_mode_event(mode)["data"]


async def _apply_edit_mode(client: _DashboardACPClient, conn, session_id: str, modes) -> None:
    """Put a new chat's session in dashboard_edit_mode, when Hermes offers that
    mode (*modes*: new_session's SessionModeState; an older Hermes offers
    none). If Hermes turns it down, the session keeps the mode it has, which
    the run shows."""
    current = str(getattr(modes, "current_mode_id", "") or "")
    available = {str(getattr(mode, "id", "")) for mode in getattr(modes, "available_modes", None) or []}
    _keep_edit_mode(client, session_id, current)
    target = dashboard_edit_mode()
    if not current or target == current or target not in available:
        return
    try:
        await asyncio.wait_for(
            conn.set_session_mode(mode_id=target, session_id=session_id),
            timeout=SET_EDIT_MODE_TIMEOUT_S,
        )
    except Exception:
        logger.warning("Hermes kept chat session %s in edit mode %s (not %s)", session_id, current, target,
                       exc_info=True)
        return
    _keep_edit_mode(client, session_id, target)
    logger.info("Chat session %s takes file edits in mode %s (approvals.mode %s)",
                session_id, target, hermes_approvals_mode())


def _session_meta(client: _DashboardACPClient, session_id: str) -> dict:
    """What the run shows of its session: its edit mode and context usage."""
    state = client.session_state.get(session_id) or {}
    meta = {}
    if "edit_mode" in state:
        meta["edit_mode"] = state["edit_mode"]
    if "usage" in state:
        meta["usage"] = state["usage"]
    return meta


def _turn_usage(result) -> dict | None:
    """The token counts a prompt's answer carries (PromptResponse.usage)."""
    usage = getattr(result, "usage", None)
    if usage is None:
        return None
    counts = {
        name: getattr(usage, name, None)
        for name in ("input_tokens", "output_tokens", "total_tokens", "thought_tokens", "cached_read_tokens")
    }
    counts = {name: value for name, value in counts.items() if isinstance(value, int) and value >= 0}
    return counts or None


def _session_jobs(session_key: str) -> list[dict]:
    """The turns sent from here on *session_key*: ones that requested it,
    new-chat turns whose session ACP has resolved to it, and turns on a
    session whose compression tip it is (the session list shows a compressed
    chat by its tip, and state.db keeps its newest rows there). Turns Hermes
    started itself (owner turns) are not among them: they never hold up a
    send, and have no message to name (see owner_turn_jobs)."""
    if not session_key:
        return []
    return [
        j for j in _jobs.values()
        if not j.get("owner_turn")
        and session_key in (j.get("requested_session_id"), j.get("session_id"), j.get("hermes_session_id"))
    ]


# Sessions Hermes's gateway refused to resume while this dashboard ran: their
# history is shown view-only from then on (routers/chat.py).
_refused_sessions: set[str] = set()


def is_refused_session(session_id: str) -> bool:
    return session_id in _refused_sessions


def _is_resume_refusal(error: Exception) -> bool:
    """Whether resume_session failed because the gateway won't hand the
    session over, rather than on the way there (a timeout, a dead child)."""
    return "not_found" in f"{error} {getattr(error, 'data', '')}"


class TurnFailure(NamedTuple):
    """Why Hermes failed a prompt, in the dashboard's words (see turn_failure).

    *retry*: whether sending the same prompt again can work (and can't run
    the work twice). *refuses_session*: Hermes won't continue the session
    from here at all. *command_answer*: for a Hermes command, this is the
    command's answer, not a failed turn. *fill*: what goes in the chat box
    instead of the failed message, when Retry is off ("" leaves the box
    alone; None hands the message back).
    """
    code: str
    message: str
    retry: bool = True
    refuses_session: bool = False
    command_answer: bool = False
    fill: str | None = None


# The gateway won't hand the session over ("not_found"): it never will.
SESSION_REFUSED = TurnFailure("not_found", REFUSED_TURN_ERROR, retry=False, refuses_session=True)
# A reason code Hermes's gateway sends (GatewayRPCError names are short
# lower_snake identifiers); anything else in "details" is Hermes's own text.
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{1,60}")
# Hermes's own copy for a lost turn (gateway_server.py _unknown_recovery):
# ids and a profile name only, so it is shown as it is when it reads exactly so.
_LOST_TURN = re.compile(
    r"unknown_execution: (do not resend accepted input; a turn in this session was lost when the "
    r"gateway restarted and its outcome is unknown \((?:your input is accepted and kept|nothing was "
    r"submitted)\)\. Send `/discard [\w-]{1,80}`(?: and `/discard [\w-]{1,80}`)* here \(or `hermes"
    r"(?: -p [\w.-]{1,64})? sessions discard [\w-]{1,80}` in a terminal\), then continue\.)"
)
_DISCARD_ID = re.compile(r"`/discard ([\w-]{1,80})`")
# The words of a slash command Hermes runs as one (gateway_server.py
# _slash_command): a name without "/", so "/etc/hosts is wrong" is a message.
_SLASH_COMMAND = re.compile(r"\s*(/[A-Za-z][\w-]*)(?:\s|$)")

LOST_TURN_ERROR = (
    "A turn in this chat was lost when Hermes's gateway restarted, and Hermes doesn't know how it "
    "ended, so it takes no new message in this chat until that turn is discarded. Send {discard} "
    "here, then continue."
)
OUTCOME_UNKNOWN_ERROR = (
    "Hermes's gateway disconnected while it ran this turn, so how it ended is unknown: it may have "
    "finished. Open this chat again from Past sessions to see; send it again only if it didn't run."
)
REPLY_LOST_ERROR = (
    "Part of this turn's stream from Hermes went missing, so its answer didn't reach the dashboard. "
    "It may have finished: open this chat again from Past sessions to see before you send it again."
)
NOT_SENT_ERROR = (
    "Hermes's gateway was disconnected, so this message never reached it. Retry it."
)
GATEWAY_UNAVAILABLE_ERROR = (
    "Hermes's gateway isn't available right now (it may be starting, restarting or updating), so "
    "nothing was sent. Retry in a moment."
)
TURN_FAILED_ERROR = (
    "Hermes couldn't finish this turn: the model or its provider returned an error (for example a "
    "rate limit, or a request it rejected). Retry once the provider answers again, or switch models."
)
READ_ONLY_SESSION_ERROR = (
    "Hermes keeps this chat read only (an older cron, subagent or API session), so it takes no new "
    "messages. Start a + New chat and send your message there."
)
DENIED_SESSION_ERROR = (
    "Hermes doesn't let web chat continue this session. Start a + New chat and send your message there."
)
# Turned down whatever was sent: the gateway, or its link to this dashboard.
_GATEWAY_FAILURES = {
    "profile_mismatch": (
        "Hermes's chat bridge reached the gateway of another Hermes profile, so it can't run chats. "
        "Restart Hermes's gateway, then retry."
    ),
    "acp_policy_unavailable": (
        "This Hermes gateway doesn't take chats from the dashboard yet. Update Hermes or restart its "
        "gateway, then retry."
    ),
    "acp_mcp_policy_unavailable": (
        "This Hermes gateway doesn't take chats from the dashboard yet. Update Hermes or restart its "
        "gateway, then retry."
    ),
}
# A command Hermes turned down, as its answer ({what} names the command). In
# a model turn they are failures, naming "your message".
_COMMAND_REFUSALS = {
    "session_busy": "Hermes is running another turn in this session (from another surface, or one it "
                    "started itself), so {what} didn't run. Send it again once that turn ends.",
    "nothing_to_compress": "Nothing to compress yet: this chat is still short.",
    "unsupported_compress_options": "Hermes doesn't take those /compress options. /compress here [N] "
                                    "keeps only the last N exchanges.",
    "unsupported_model_options": "Hermes doesn't take /model with --global, --once or --refresh, or "
                                 "without a model, in a chat session: name the model to switch this "
                                 "session to.",
    "model_resolution_failed": "Hermes couldn't find that model. Check its name and send {what} again.",
    "model_switch_cancelled": "The model switch was cancelled: the session keeps its model.",
    "revision_conflict": "This session changed while {what} was on its way (another surface updated "
                         "it), so it wasn't applied. Send it again.",
    "stale_generation": "This session moved on while {what} was on its way, so it wasn't applied. "
                        "Send it again.",
    "invalid_params": "Hermes couldn't take {what} with those arguments.",
    "unsupported_control": "Hermes can't run {what} in this session.",
    "unsupported_command": "Hermes can't run {what} in this session.",
    "execution_not_ready": "Hermes isn't ready to run {what} in this session yet. Try again in a moment.",
    "not_ready": "Hermes isn't ready to run {what} in this session yet. Try again in a moment.",
    "permission_denied": "Hermes didn't let web chat run {what} in this session.",
}
# Hermes's own sentence for `/compress --aggressive`
# (agent/conversation_compression_manual.py AGGRESSIVE_UNSUPPORTED).
_AGGRESSIVE_UNSUPPORTED = "--aggressive is not supported"


def _failure_details(error: BaseException) -> str:
    """What Hermes said about a failed request: its ACP error's data
    "details" (the acp library carries Hermes's exception text there)."""
    data = getattr(error, "data", None)
    details = data.get("details") if isinstance(data, dict) else None
    return details.strip() if isinstance(details, str) else ""


def failure_code(error: BaseException) -> str:
    """The reason code of a failed ACP request ("" if it carries none)."""
    details = _failure_details(error)
    return details if _REASON_CODE.fullmatch(details) else ""


def command_of(text: str) -> str:
    """The slash command *text* is, as Hermes would run it ("" for a message)."""
    match = _SLASH_COMMAND.match(text or "")
    return match.group(1).lower() if match else ""


# A number of one of web chat's own lists (/queue list, /sessions, a
# question's choices), as typed or posted: ASCII digits only (str.isdigit
# takes "²", which int() refuses), and no more of them than such a number
# has (int() refuses more than 4300). Unchecked, either was an HTTP 500
# (CB4, round 17).
_LIST_NUMBER = re.compile(r"[0-9]{1,9}")


def list_number(text: str) -> int | None:
    """The number *text* is in one of web chat's lists (see _LIST_NUMBER),
    None when it is none: the caller then gives its own "no such" answer."""
    return int(text) if _LIST_NUMBER.fullmatch(text) else None


def turn_failure(error: BaseException, command: str = "") -> TurnFailure | None:
    """Why Hermes failed a request, in the dashboard's words; None when the
    error is not one of Hermes's (a dead child, a timeout, a bug here).

    Hermes v0.23 never answers a prompt it won't run with a stop reason: it
    fails it. *command* is the Hermes command the prompt was ("/compress"),
    "" for a message; a command's refusal is that command's answer.
    """
    details = _failure_details(error)
    if not details:
        return None
    if details.startswith("unknown_execution:"):
        ids = _DISCARD_ID.findall(details)
        lost = _LOST_TURN.fullmatch(details)
        message = (lost.group(1)[0].upper() + lost.group(1)[1:] if lost
                   else LOST_TURN_ERROR.format(discard=" and ".join(f"`/discard {i}`" for i in ids)
                                               or "`/discard <id>`"))
        # Hermes takes /discard alone until the lost turn is settled.
        return TurnFailure("unknown_execution", message, retry=False,
                           fill=f"/discard {ids[0]}" if ids else "")
    if details.startswith("Gateway disconnected; turn outcome is unknown"):
        # Sent again, the work could run twice.
        return TurnFailure("outcome_unknown", OUTCOME_UNKNOWN_ERROR, retry=False, fill="")
    if details.startswith("Gateway disconnected before the request was sent"):
        return TurnFailure("not_sent", NOT_SENT_ERROR)
    if re.match(r"Gateway (?:could not start|inaccessible|[a-z_]+):", details):
        return TurnFailure("gateway_unavailable", GATEWAY_UNAVAILABLE_ERROR)
    what = command or "your message"
    if details.startswith(_AGGRESSIVE_UNSUPPORTED):
        return TurnFailure("unsupported_compress_options",
                           "/compress --aggressive isn't supported: /compress here [N] keeps only the "
                           "last N exchanges, and /undo drops turns.", command_answer=bool(command))
    if not _REASON_CODE.fullmatch(details):
        return None  # Hermes's own text, which may name paths or settings
    code = details
    if code == "admitted_turn_failed":
        return TurnFailure(code, TURN_FAILED_ERROR)
    if code == "session_replay_gap":
        return TurnFailure(code, REPLY_LOST_ERROR, retry=False, fill="")
    if code == "not_found":
        return SESSION_REFUSED
    if code == "session_read_only":
        return TurnFailure(code, READ_ONLY_SESSION_ERROR, retry=False, refuses_session=True)
    if code == "permission_denied" and not command:
        return TurnFailure(code, DENIED_SESSION_ERROR, retry=False, refuses_session=True)
    if code in _GATEWAY_FAILURES:
        return TurnFailure(code, _GATEWAY_FAILURES[code])
    if code == "acp_content_invalid":
        return TurnFailure(code, "Hermes couldn't read this message's content.", retry=False)
    if code in _COMMAND_REFUSALS:
        return TurnFailure(code, _COMMAND_REFUSALS[code].format(what=what), command_answer=bool(command))
    return TurnFailure(code, f"Hermes couldn't run {what} ({code}).")


async def _resume_session(bridge, conn, job: dict, session_id: str) -> bool:
    """Set *session_id* up on *conn*'s child for the job's turn. False once
    Hermes won't hand the session over: the job has failed then, and the
    session is view only from now on."""
    try:
        resp = await asyncio.wait_for(
            conn.resume_session(cwd=str(Path.home()), session_id=session_id),
            timeout=SESSION_SETUP_TIMEOUT_S,
        )
    except Exception as e:
        failure = turn_failure(e)
        if failure is None or not failure.refuses_session:
            if not _is_resume_refusal(e):
                raise
            failure = SESSION_REFUSED
        logger.warning(
            "Hermes refused to resume session %s for chat turn %s (%s)",
            session_id, job.get("job_id", ""), failure.code,
        )
        _apply_failure(job, failure, session_id)
        return False
    tip = _compression_tip(resp)
    if tip and tip != session_id:
        job["hermes_session_id"] = tip
    bridge.client.mark_loaded(conn, session_id, tip or session_id)
    # A chat continued here keeps the edit mode it has (see dashboard_edit_mode).
    _keep_edit_mode(bridge.client, session_id,
                    str(getattr(getattr(resp, "modes", None), "current_mode_id", "") or ""))
    return True


def _apply_failure(job: dict, failure: TurnFailure, session_id: str) -> None:
    """Record on the job how Hermes failed its prompt (see turn_failure)."""
    if failure.command_answer and _is_command_job(job):
        # A Hermes command Hermes turned down: that is the command's answer,
        # not a failed turn.
        job["reply_start"] = len(job["chunks"])
        job["chunks"].append(failure.message)
        job["hermes_reply"] = True
        job["stop_reason"] = "end_turn"
        job["command_refused"] = failure.code
        return
    job["error"] = failure.message
    # What a card's send reads: whether Hermes ever got the prompt (card_send._never_delivered, _in_doubt).
    job["error_code"] = failure.code
    if failure.refuses_session:
        # Hermes won't continue the session from here: the same prompt there
        # would be refused the same way (see _retryable_job).
        job["stop_reason"] = "refusal"
        if session_id:
            _refused_sessions.add(session_id)
    if not failure.retry:
        job["retry"] = False
        # chat.js takes the Retry away, and puts "fill" in the chat box in
        # place of the failed message (see TurnFailure).
        info = {"retry": False}
        if failure.fill is not None:
            info["fill"] = failure.fill
        job["events"].append({"event": "fail_info", "data": info})
        job["wakeup"].set()


def session_run_states() -> dict[str, str]:
    """What the dashboard's turns are doing, by session: "approval" (a tool
    waits on the user), "running" or "queued". Reads _jobs: call it on the
    event loop, never from a worker thread."""
    rank = {"queued": 0, "running": 1, "approval": 2}
    states: dict[str, str] = {}
    for job in list(_jobs.values()):
        session_id = job.get("session_id") or job.get("requested_session_id")
        if job.get("done") or not session_id:
            continue
        if job.get("state") == "running":
            state = "approval" if job.get("approvals_pending") else "running"
        elif job.get("state") == "waiting":
            state = "queued"
        else:
            continue
        # The session list may show the chat by its compression tip.
        for key in {session_id, job.get("hermes_session_id") or session_id}:
            if rank[state] > rank.get(states.get(key), -1):
                states[key] = state
    return states


def run_totals() -> dict[str, int]:
    """How many turns run, and how many of them wait on an approval, new
    chats without a session yet included. Call it on the event loop."""
    running = [j for j in list(_jobs.values()) if not j.get("done") and j.get("state") == "running"]
    return {
        "running": len(running),
        "approval": sum(1 for j in running if j.get("approvals_pending")),
    }


def _mark_seen_quietly(session_id: str, at: float) -> None:
    """A chat sent from here is one the user uses here (chat_reads): it is
    tracked, and seen up to the send. It runs off the loop, and the turn never
    waits on it (another writer may hold dashboard.db) or fails with it."""
    from app.services import chat_reads

    def mark() -> None:
        try:
            chat_reads.mark_seen(session_id, at)
        except Exception:
            logger.warning("Could not record chat session %s as seen", session_id, exc_info=True)

    asyncio.get_running_loop().run_in_executor(None, mark)


def running_session_job(session_key: str) -> dict | None:
    """The turn running on *session_key*."""
    return next((j for j in _session_jobs(session_key) if j.get("state") == "running"), None)


def queued_session_jobs(session_key: str) -> list[dict]:
    """The turns queued on *session_key* (see enqueue_chat_job), in the order
    they will run. A started one leaves this list once it is running."""
    return [j for j in list_queued_jobs(session_key) if j.get("state") == "waiting"]


def finished_session_jobs(session_key: str) -> list[dict]:
    """The turns that ran in *session_key* and are over, in the order they
    started. Each is kept JOB_TTL_S after it ends (see _prune_jobs). A turn
    that asked for the session but Hermes resumed into a new one ran there."""
    return sorted(
        (
            j for j in _session_jobs(session_key)
            if j.get("done") and session_key in (j.get("session_id"), j.get("hermes_session_id"))
            and j.get("started_at") is not None
        ),
        key=lambda j: j["started_at"],
    )


def _session_busy(session_key: str) -> bool:
    """True until every turn on *session_key* is done.

    That outlasts the "running" state: a finishing turn still records its
    success and starts the turn queued behind it, which then waits for the
    session lock as "waiting". A send let in meanwhile would take the lock
    ahead of the queued turn.
    """
    return any(not j.get("done") for j in _session_jobs(session_key))


def follow_up_session_id(session_id: str, pending_job: str = "") -> str | None:
    """The session a chat send continues.

    A chat whose first turn has not reported its session id yet sends that
    turn's job id as *pending_job*. While the turn runs, the follow-up is
    rejected like any send to a busy session (ValueError); once it is over,
    the follow-up continues the session the turn resolved, or starts a new one
    if it never got one.
    """
    if session_id or not pending_job:
        return session_id or None
    job = _jobs.get(pending_job)
    if job is None:
        return None
    if job.get("state") == "running":
        raise ValueError(f"Job {pending_job!r} is still running this chat's first turn")
    return job.get("session_id") or None


def _job_record(text: str, session_id: str | None, visible_text: str | None,
                plain_text: bool, project: str, state: str) -> dict:
    """A new turn's entry in the job table (see start_chat_job)."""
    meta = build_run_meta()
    meta["session_id"] = session_id or ""
    return {
        "job_id": uuid.uuid4().hex,
        "text_in": text,
        "visible_text": visible_text or text,
        "plain_text": plain_text,
        "project": project,
        "requested_session_id": session_id,
        "session_id": session_id,
        "chunks": [],          # every streamed assistant delta, in order
        "reply_start": 0,      # chunks from here on follow the last tool call
        "events": [{"event": "run_meta", "data": meta}],
        "emitted": 0,          # legacy text cursor (kept for active jobs)
        "event_emitted": 0,    # SSE progress cursor into events
        "tool_started": {},    # tool_call_id -> monotonic start time
        "wakeup": asyncio.Event(),
        "done": False,
        "error": None,
        "stop_reason": None,
        "created": time.monotonic(),
        "state": state,
    }


def start_chat_job(text: str, session_id: str | None = None,
                   visible_text: str | None = None, plain_text: bool = False,
                   project: str = "") -> str:
    """Kick off a chat turn as an asyncio task on the running loop.

    Must be called from async route code.  *text* is the exact prompt Hermes
    gets, hidden project context included; *visible_text* is what the user
    typed (defaults to *text*).  *project* is the slug of the project whose
    context *text* carries, if any: a retry builds that context again from
    *visible_text*, as a send would, and otherwise sends *text* again.
    *plain_text* marks a Hermes command (/context, /version, ...): Hermes
    answers it in its own words, a chunk without a messageId, and that is the
    turn's answer, where in a model's turn it is a notice (session_update).
    """
    require_local("Chat")
    _prune_jobs()
    session_key = session_id or ""
    # Reject duplicate concurrent sends to the same session.
    if session_key and _session_busy(session_key):
        raise ValueError(
            f"Session {session_key!r} already has an active turn"
        )

    job = _job_record(text, session_id, visible_text, plain_text, project, "running")
    _jobs[job["job_id"]] = job
    job["task"] = asyncio.get_running_loop().create_task(_run_chat_turn(job))
    return job["job_id"]


def _total_waiting() -> int:
    return sum(len(q) for q in _session_queues.values())


def _emit_job_state(job: dict, state: str) -> None:
    """Record a state transition as a countable SSE event."""
    job["state"] = state
    job["events"].append({"event": "job_state", "data": state})
    job["wakeup"].set()


class QueueFull(ValueError):
    """The session (or the dashboard) has as many turns queued as it takes."""


def enqueue_chat_job(text: str, session_id: str,
                     visible_text: str | None = None, plain_text: bool = False,
                     project: str = "") -> str:
    """Queue a chat turn for a session with an *active* running/routed job.

    The job starts waiting and becomes running once the active turn finishes
    (no ACP cancel, no cross-session interference).  *text*, *visible_text*,
    *plain_text* and *project* are as for start_chat_job.  Raises ValueError
    when the session has no active slot, QueueFull when per-session / global
    queue limits are exhausted.
    """
    _prune_jobs()
    session_key = session_id or ""
    if not session_key:
        raise ValueError("A session id is required to enqueue a job")

    # Must have an active turn whose session lock will dequeue us.
    queue = _session_queues.get(session_key)
    if queue is None:
        raise ValueError(
            f"Session {session_id!r} has no active job — send directly"
        )

    if len(queue) >= MAX_QUEUED_PER_SESSION:
        raise QueueFull(
            f"Session {session_id!r} queue is at capacity ({MAX_QUEUED_PER_SESSION})"
        )
    if _total_waiting() >= MAX_QUEUED_TOTAL:
        raise QueueFull("Global queue is at capacity")

    job = _job_record(text, session_id, visible_text, plain_text, project, "waiting")
    _jobs[job["job_id"]] = job
    queue.append(job["job_id"])
    _emit_job_state(job, "waiting")
    return job["job_id"]


def chat_running_job(session_id: str, pending_job: str = "") -> dict | None:
    """The turn running in the chat a send names: by its session, or for a
    new chat whose first turn has no session id yet, by that turn's job."""
    if session_id:
        return running_session_job(session_id)
    job = _jobs.get(pending_job) if pending_job else None
    return job if job is not None and job.get("state") == "running" else None


def chat_busy(session_id: str, pending_job: str = "") -> bool:
    """Whether a send to this chat would find a turn running or queued in it
    (see _session_busy); named as for follow_up_session_id."""
    if session_id:
        return _session_busy(session_id)
    job = _jobs.get(pending_job) if pending_job else None
    if job is None:
        return False
    if not job.get("done"):
        return True
    return bool(job.get("session_id")) and _session_busy(job["session_id"])


def chat_queue_key(session_id: str, pending_job: str = "") -> str:
    """The session whose queue this chat's turns wait in: its own, or the one
    its first turn resolved; "" while that turn has none yet. A chat opened by
    its compression tip, while a turn sent under its root runs or waits there
    (see _session_jobs), waits in that turn's queue: the one its turn asked for."""
    if session_id:
        if session_id in _session_queues:
            return session_id
        live = next((j for j in _session_jobs(session_id) if not j.get("done")), None)
        if live is None:
            return session_id
        return live.get("requested_session_id") or live.get("session_id") or session_id
    job = _jobs.get(pending_job) if pending_job else None
    return str((job or {}).get("session_id") or "")


# /steer into a running turn (steer_running_turn). Hermes takes a steer only
# once the turn it targets has started there; the dashboard waits for the
# turn's first update (bounded), then for Hermes's one-line answer.
STEER_START_TIMEOUT_S = 15.0
STEER_ACK_TIMEOUT_S = 20.0
# After the answer, the steer's prompt ends at once; it is not waited on longer.
STEER_PROMPT_GRACE_S = 5.0
STEER_POLL_S = 0.1
# A /steer still on its way this long after it was sent (its request went
# away before steer_running_turn decided) no longer holds anything up.
STEER_ADOPT_MARGIN_S = 2.0
# What Hermes's gateway says when it turns a steer down (GatewayRPCError
# names, carried as the ACP error's data "details").
STEER_REFUSALS = {
    "permission_denied": "Hermes didn't let web chat steer this run.",
    "unsupported_control": "Hermes can't steer this run: its session doesn't take steering.",
    "not_ready": "Hermes isn't ready to take a steer for this run yet. Try again in a moment.",
    "not_found": "Hermes no longer has this chat's session, so it couldn't take the steer.",
}
_STEER_REFUSAL_CODE = re.compile(r"[a-z][a-z0-9_]{1,40}")


def steer_ack_text(guidance: str) -> str:
    """The line Hermes's ACP adapter answers a /steer with once the running
    turn has it (acp_adapter/gateway_commands.py _steer)."""
    return f"⏩ Steer queued for the active turn: {guidance[:80]}{'...' if len(guidance) > 80 else ''}"


class SteerRefused(Exception):
    """Hermes turned a /steer down; the message says why, for the chat."""


def _steer_refusal(error: Exception) -> str:
    data = getattr(error, "data", None)
    code = data.get("details") if isinstance(data, dict) else None
    code = code if isinstance(code, str) and _STEER_REFUSAL_CODE.fullmatch(code) else ""
    # Any other failure Hermes names (a lost turn, a busy session) reads as
    # it would for any prompt (turn_failure).
    failure = None if code in STEER_REFUSALS else turn_failure(error, "/steer")
    reason = STEER_REFUSALS.get(code) or (failure.message if failure else None) or (
        f"Hermes turned the steer down ({code or type(error).__name__})."
    )
    return f"{reason} The running turn goes on as it was; your steer is still in the box."


def _note_steer(job: dict, guidance: str) -> Callable[[asyncio.Future], None]:
    """Once Hermes has the steer, the running turn's timeline says so."""
    def note(ack: asyncio.Future) -> None:
        if ack.cancelled() or job.get("done"):
            return
        job["events"].append({"event": "steer", "data": {"text": guidance}})
        job["wakeup"].set()
    return note


def _retrieve_when_done(prompt: asyncio.Future) -> None:
    """A prompt nobody waits on any more: take its outcome when it comes."""
    def retrieve(done: asyncio.Future) -> None:
        if not done.cancelled():
            done.exception()
    prompt.add_done_callback(retrieve)


def _when_both_done(first: asyncio.Future, second: asyncio.Future) -> asyncio.Future:
    """A future that is done once *first* and *second* both are."""
    both = asyncio.get_running_loop().create_future()

    def check(_):
        if first.done() and second.done() and not both.done():
            both.set_result(None)

    first.add_done_callback(check)
    second.add_done_callback(check)
    return both


def _is_started(job_id: str) -> bool:
    job = _jobs.get(job_id)
    return job is not None and not job.get("done") and (
        job.get("state") == "running" or job.get("task") is not None
    )


def _stays_ahead_of_steer(queued_id: str) -> bool:
    """Whether a queued turn stays ahead of a /steer Hermes made the
    session's next prompt (_adopt_steer_prompt): it is over, or Hermes has
    its prompt already (an earlier adopted steer, or a turn that sent its
    own). One that started but hasn't sent its prompt yet runs after the
    steer, as in Hermes (F3, round 16)."""
    ahead = _jobs.get(queued_id)
    return ahead is None or bool(ahead.get("done")) or bool(ahead.get("prompted"))


def _steers_in_flight(job: dict) -> list[dict]:
    """The /steers sent into *job* (steer_running_turn) that Hermes hasn't
    answered, nor steer_running_turn adopted, yet: Hermes may have made one
    the session's newest prompt already."""
    now = time.monotonic()
    return [
        steer for steer in job.get("steers", ())
        if steer["adopted"] is None and not steer["ack"].done() and not steer["prompt"].done()
        and now < steer["sent"] + STEER_ACK_TIMEOUT_S + STEER_ADOPT_MARGIN_S
    ]


async def _until_steers_land(job: dict, prompt: asyncio.Future) -> None:
    """Wait while a /steer sent into *job* is on its way (_steers_in_flight),
    or until *prompt*, the turn's own, is done. Within STEER_ACK_TIMEOUT_S
    Hermes answers it, or steer_running_turn adopts it as the session's next
    prompt (and marks *job* "stop_unreachable")."""
    while not prompt.done():
        flying = _steers_in_flight(job)
        if not flying:
            return
        watched = {prompt}
        for steer in flying:
            watched |= {steer["ack"], steer["prompt"]}
        await asyncio.wait(watched, timeout=STEER_POLL_S, return_when=asyncio.FIRST_COMPLETED)


def _steers_ahead(session_key: str) -> list[dict]:
    """The /steers sent into a turn of *session_key* that Hermes may run as
    the session's next prompt, and that no turn here has run out yet: on
    their way still, or adopted by a turn not over yet."""
    now = time.monotonic()
    ahead = []
    for other in _session_jobs(session_key):
        for steer in other.get("steers", ()):
            if steer["prompt"].done() or (steer["ack"].done() and not steer["ack"].cancelled()):
                continue  # Hermes answered it: handed to the run, or run out
            adopted = steer["adopted"]
            if adopted is not None:
                if not adopted.get("done"):
                    ahead.append(steer)
            elif now < steer["sent"] + STEER_ACK_TIMEOUT_S + STEER_ADOPT_MARGIN_S:
                ahead.append(steer)
    return ahead


async def _wait_for_steers(job: dict) -> None:
    """Before a turn takes its session, wait while a /steer sent into the
    session's last turn may be Hermes's next prompt (_steers_ahead), or until
    the turn is stopped. That turn can end while the steer is still on its
    way, and start this one; Hermes then runs the steer first, and the turn
    adopted for it shows it (F3, round 16). An adopted turn waits for none:
    its prompt is Hermes's already."""
    key = str(job.get("requested_session_id") or "")
    if not key or job.get("adopted_prompt") is not None:
        return
    stop = _stop_future(job)
    while not stop.done():
        steers = _steers_ahead(key)
        if not steers:
            return
        watched = {stop}
        for steer in steers:
            watched |= {steer["ack"], steer["prompt"]}
            task = (steer["adopted"] or {}).get("task")
            if task is not None:
                watched.add(task)
        await asyncio.wait(watched, timeout=STEER_POLL_S * 5, return_when=asyncio.FIRST_COMPLETED)


async def _wait_for_unfinished_adopted(bridge, conn, job: dict, session_id: str,
                                       prompt: asyncio.Future) -> None:
    """An adopted /steer's turn waits for the session's unfinished prompt
    (F2, round 16): Hermes runs its own *prompt* after that one, and until
    then the session's updates are that one's. Stopped meanwhile, it cancels
    *prompt* at once (the session's newest, so Hermes's cancel reaches it)
    and still waits, so it ends without what the other one sends."""
    stop = _stop_future(job)
    await bridge.client.wait_for_unfinished(session_id, stop)
    if stop.done() and session_id in bridge.client.unfinished and not prompt.done():
        with contextlib.suppress(Exception):
            await asyncio.wait_for(conn.cancel(session_id=session_id), timeout=10)
        await bridge.client.wait_for_unfinished(session_id)


def _adopt_steer_prompt(running: dict, prompt: asyncio.Future, ack: asyncio.Future,
                        guidance: str, visible_text: str) -> str:
    """Turn a /steer Hermes made the session's next prompt into a turn here.

    Hermes runs an idle steer as a plain prompt, after the turn in flight: the
    running turn ended (or had not started at Hermes) by the time the steer
    reached it. That prompt is already Hermes's, so it waits ahead of the
    turns queued here whose prompts Hermes doesn't have yet, behind earlier
    adopted steers (F3), and, once the running turn is over, takes the
    session's updates, never sent again. Should Hermes's answer to the steer
    still come (it was only slow), the turn shows it.

    While the running turn still runs, Hermes's newest prompt on the session
    is now this one, and Hermes's cancel reaches only that: the running turn
    can't be stopped from here until it ends (F2b, round 16). It says so, a
    Stop of it is refused (request_stop), and a stall gives up on it without
    a cancel (_prompt_until_stalled).
    """
    key = running.get("requested_session_id") or running["session_id"]
    job = _job_record(f"/steer {guidance}", key, visible_text, False, "", "waiting")
    job["session_id"] = running["session_id"]
    if running.get("hermes_session_id"):
        job["hermes_session_id"] = running["hermes_session_id"]
    job["conn"], job["bridge"] = running["conn"], running["bridge"]
    job["adopted_prompt"], job["steer_ack"] = prompt, ack
    job["prompted"] = True
    _jobs[job["job_id"]] = job
    for steer in running.get("steers", ()):
        if steer["prompt"] is prompt:
            steer["adopted"] = job
    if not running.get("done"):
        _mark_stop_unreachable(running, ack)
    queue = _session_queues.get(key)
    if queue is None:
        # Nothing runs or waits on the session any more: it starts now.
        job["task"] = asyncio.get_running_loop().create_task(_run_chat_turn(job))
        return job["job_id"]
    position = 0
    while position < len(queue) and _stays_ahead_of_steer(queue[position]):
        position += 1
    queue.insert(position, job["job_id"])
    _emit_job_state(job, "waiting")
    if running.get("done") and all((_jobs.get(ahead) or {"done": True}).get("done") for ahead in queue[:position]):
        # The running turn's end already started whatever waited (a turn now
        # behind this one, which waits for it: _wait_for_steers): no turn
        # ahead of this one will start it.
        job["task"] = asyncio.get_running_loop().create_task(_run_chat_turn(job))
    return job["job_id"]


def _mark_stop_unreachable(running: dict, ack: asyncio.Future) -> None:
    """*running* can't be stopped from here: a /steer of it is Hermes's
    newest prompt on the session (_adopt_steer_prompt), until Hermes answers
    the steer after all (it was only slow, and the run has it). The mark is a
    future, done once it is taken off: a Stop pressed before waits on it
    (_prompt_until_stalled)."""
    if not running.get("stop_unreachable"):
        running["stop_unreachable"] = asyncio.get_running_loop().create_future()
    note = _notice_event(STEER_QUEUED_NOTE)
    if note is not None:
        running["events"].append(note)
        running["wakeup"].set()

    def answered(done: asyncio.Future) -> None:
        reachable = None if done.cancelled() else running.pop("stop_unreachable", None)
        if reachable is not None:
            reachable.set_result(None)

    ack.add_done_callback(answered)


async def steer_running_turn(session_id: str, pending_job: str, guidance: str,
                             visible_text: str = "") -> dict | None:
    """Send /steer *guidance* into the turn running in this chat.

    Hermes (v0.23's gateway) hands the guidance to the running turn, which
    reads it after its next tool call, and answers with one line on that
    turn's own update stream: the ACP client takes exactly that line out
    (expect_ack). The prompt goes out beside the running one, on its child
    and session, without the session's turn lock.

    Returns None when no turn runs in the chat (the caller sends the steer as
    the next message, as Hermes would); {"kind": "steered", "text": ...} once
    Hermes has it; {"kind": "queued", "job_id": ...} when Hermes made it the
    next prompt instead (see _adopt_steer_prompt). Raises SteerRefused.
    Must be called from async route code.
    """
    from acp.schema import TextContentBlock

    job = chat_running_job(session_id, pending_job)
    if job is None:
        return None
    if job.get("after_owner_turn"):
        # It took the session over from a turn Hermes started itself, which
        # Hermes runs first: what it heard may be that turn's, so Hermes may
        # not have started it yet. Hermes would then queue the steer as a
        # prompt of its own, the session's newest, which its cancel reaches
        # instead of this turn's: Stop couldn't end this turn (F2b, round 16).
        raise SteerRefused(
            "Hermes runs this message after a run it started itself in this chat, so a steer can't "
            "reach it yet. The running turn goes on as it was; your steer is still in the box."
        )
    # Hermes steers only a turn it has started: one that has said something
    # has. A turn quiet for longer is steered anyway once its prompt is out.
    deadline = time.monotonic() + STEER_START_TIMEOUT_S
    while not job.get("heard") and not job.get("done") and time.monotonic() < deadline:
        await asyncio.sleep(STEER_POLL_S)
    target, bridge, conn = job.get("session_id"), job.get("bridge"), job.get("conn")
    if (job.get("done") or not target or bridge is None or conn is None
            or bridge.client.active.get(target) is not job):
        return None
    client = bridge.client
    ack = client.expect_ack(target, steer_ack_text(guidance))
    ack.add_done_callback(_note_steer(job, guidance))
    prompt = asyncio.ensure_future(conn.prompt(
        prompt=[TextContentBlock(type="text", text=f"/steer {guidance}")],
        session_id=target,
    ))
    # Until Hermes answers it, it may become the session's newest prompt:
    # a Stop of the turn waits for that (_until_steers_land), and so does the
    # session's next turn (_wait_for_steers).
    job.setdefault("steers", []).append(
        {"prompt": prompt, "ack": ack, "sent": time.monotonic(), "adopted": None})
    deadline = time.monotonic() + STEER_ACK_TIMEOUT_S
    while not (ack.done() or prompt.done() or job.get("done")) and time.monotonic() < deadline:
        await asyncio.wait({ack, prompt}, timeout=STEER_POLL_S, return_when=asyncio.FIRST_COMPLETED)
    if ack.done():
        await asyncio.wait({prompt}, timeout=STEER_PROMPT_GRACE_S)
        _retrieve_when_done(prompt)
        return {"kind": "steered", "text": ack.result()}
    if prompt.done():
        client.drop_ack(target, ack)
        ack.cancel()
        try:
            result = prompt.result()
        except Exception as e:
            logger.warning("Hermes turned down a /steer on session %s", target, exc_info=True)
            raise SteerRefused(_steer_refusal(e)) from None
        if getattr(result, "stop_reason", None) == "refusal":
            raise SteerRefused(_steer_refusal(RuntimeError("refusal")))
        # Hermes answered it some other way (in words this dashboard doesn't
        # know): the running turn still has it.
        _note_steer(job, guidance)(ack)
        return {"kind": "steered", "text": "Hermes took the steer for the running turn."}
    # The running turn ended first, or Hermes is still holding the steer.
    return {"kind": "queued", "job_id": _adopt_steer_prompt(job, prompt, ack, guidance, visible_text)}


class RetryRejected(Exception):
    """Why a turn can't be retried: "expired" (unknown, or pruned JOB_TTL_S
    after it finished), "running" (it is still running or queued),
    "not_failed" (it completed, or was removed from its queue; a stopped one
    can be retried), "retried" (already), "refused" (Hermes refused it: it can't
    continue the session), "not_retryable" (Hermes failed it in a way that
    rules out sending it again as it was: a lost turn, an unknown outcome; or
    the dashboard stopped it, see _prompt_until_stalled),
    "busy" (its session can't take or queue another
    turn now), "handoff_done" (the hand-off it carried out was done since, by
    another turn), "handoff_running" (the hand-off it carried out is running
    again in another turn) or "handoff_unchecked" (whether that hand-off was
    done since could not be read: dashboard.db failed, e.g. stayed locked)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _retryable_job(job_id: str) -> dict:
    """The failed turn *job_id*, if nothing in the job table stops a retry of
    it now; else RetryRejected."""
    _prune_jobs()
    job = _jobs.get(job_id)
    if job is None:
        raise RetryRejected("expired")
    if job.get("state") in ("running", "waiting"):
        raise RetryRejected("running")
    # A stopped turn can be sent again too: the user ended it, not Hermes.
    if job.get("state") not in ("failed", "stopped"):
        raise RetryRejected("not_failed")
    if job.get("retry_job_id"):
        raise RetryRejected("retried")
    if job.get("stop_reason") == "refusal":
        # Hermes can't continue this session (REFUSED_TURN_ERROR): the same
        # prompt there would be refused the same way.
        raise RetryRejected("refused")
    if job.get("retry") is False:
        # Hermes said not to send it again as it was (see TurnFailure): its
        # turn was lost, or may have run. Or it is a Board card's, which the
        # Board has to send.
        raise RetryRejected("not_retryable")
    if job.get("handoff") in live_handoffs():
        # Its suggestion was started again (Do it) after this attempt failed.
        raise RetryRejected("handoff_running")
    return job


async def retry_chat_job(job_id: str, chat_session_id: str = "", pending_job: str = "") -> str:
    """Send a failed turn's message again, in its chat's session.

    It goes out as a send of it would now: a message in a project's chat gets
    the project's context as it is now (none once the project is deleted, also
    when another was made under its name since),
    and any other turn sends its exact prompt again.

    The session is the one the turn resolved. One that failed before it got a
    session is retried in the session its chat went on in: *chat_session_id*
    and *pending_job* name it as for a send (see follow_up_session_id), and a
    chat with none yet gets a new one. The retry starts at once when that
    session is idle; otherwise it waits behind the session's running turn,
    and its stream reports "waiting" until it starts.  Returns the new job's
    id.

    Must be called from async route code: dashboard.db and the project are
    read in worker threads, and the job table only on the event loop.
    """
    job = _retryable_job(job_id)
    if job.get("handoff"):
        # Hand-offs name another page's request (a Daily Overview suggestion),
        # which imports this module.
        from app.services.daily_actions import is_handoff_done

        try:
            done = await asyncio.to_thread(is_handoff_done, job["handoff"])
        except sqlite3.Error as e:
            logger.warning(
                "Retry of chat turn %s could not check its hand-off: %s",
                job_id, type(e).__name__,
            )
            raise RetryRejected("handoff_unchecked") from None
        if done:
            # Its suggestion was started again (Do it) after this attempt
            # failed, and that run completed it: a suggestion runs once.
            raise RetryRejected("handoff_done")
    text = job["text_in"]
    if job.get("project"):
        project_context = await asyncio.to_thread(
            get_project_chat_context, job["project"], job.get("project_seen", 0.0))
        text = with_file_note(apply_project_chat_context(job["visible_text"], project_context))
    # Other requests ran during those reads: another Retry of this turn may
    # have gone through, or a Do it started its suggestion again.
    job = _retryable_job(job_id)
    try:
        session_id = job.get("session_id") or follow_up_session_id(chat_session_id, pending_job)
        if session_id and _session_busy(session_id):
            new_job_id = enqueue_chat_job(
                text, session_id, visible_text=job["visible_text"],
                plain_text=job.get("plain_text", False), project=job.get("project", ""),
            )
        else:
            new_job_id = start_chat_job(
                text, session_id, visible_text=job["visible_text"],
                plain_text=job.get("plain_text", False), project=job.get("project", ""),
            )
    except ValueError:
        raise RetryRejected("busy") from None
    job["retry_job_id"] = new_job_id
    # The retry is the same request run again: a Daily Overview hand-off
    # counts as done once it completes (the failed attempt never ran it).
    if job.get("on_success") is not None:
        on_turn_success(new_job_id, job["on_success"])
    if job.get("handoff"):
        assign_handoff(new_job_id, job["handoff"])
    assign_project_seen(new_job_id, job.get("project_seen", 0.0))
    return new_job_id


def list_queued_jobs(session_id: str) -> list[dict]:
    """Snapshot of waiting jobs for a session, ordered FIFO."""
    queue = _session_queues.get(session_id)
    if not queue:
        return []
    return [
        _jobs[jid]
        for jid in queue
        if _jobs.get(jid)
    ]


def _removable(job: dict | None) -> bool:
    """A turn still waiting here, whose prompt Hermes doesn't have yet (an
    adopted /steer's is Hermes's already: removing it here wouldn't stop it)."""
    return (job is not None and job.get("state") == "waiting"
            and job.get("adopted_prompt") is None)


def _cancel_queued_job(job: dict) -> None:
    """End the waiting turn *job* as removed from its queue: "cancelled",
    and over. One the turn ahead of it had started already (it waits for a
    /steer's turn, or for the session's lock, still "waiting": _is_started)
    has a task: that is ended as a Stop ends one, by its Stop future, and
    sends nothing once it wakes (see _run_chat_turn). Left alone, it sent
    the removed message once the session was free (CB1, round 17)."""
    _emit_job_state(job, "cancelled")
    _mark_done(job)
    if job.get("task") is not None:
        stop = _stop_future(job)
        if not stop.done():
            stop.set_result("user")
    job["wakeup"].set()


def remove_queued_job(job_id: str, session_id: str) -> bool:
    """Remove a *waiting* job from its session queue.  Returns False if not
    found, or not removable (see _removable)."""
    job = _jobs.get(job_id)
    if not _removable(job):
        return False
    queue = _session_queues.get(session_id)
    if queue and job_id in queue:
        queue.remove(job_id)
    _cancel_queued_job(job)
    return True


def clear_queued_jobs(session_id: str) -> int:
    """Cancel every removable waiting job for a session (see _removable): the
    turn at the head that already runs, and an adopted /steer, stay.  Returns
    how many were removed."""
    queue = _session_queues.get(session_id)
    if not queue:
        return 0
    removed = 0
    for jid in list(queue):
        job = _jobs.get(jid)
        if _removable(job):
            queue.remove(jid)
            _cancel_queued_job(job)
            removed += 1
    return removed


def request_stop(job_id: str, reason: str = "user") -> str:
    """Stop the turn *job_id* (its Stop, /stop, or a message that interrupts
    it), for *reason* (STOP_REASONS). Returns what happened:

    "stopping"  it runs, or is about to: its prompt is cancelled on its own
                child and session (_prompt_until_stalled), and it ends
                "stopped" once Hermes confirms, or at once if Hermes never
                had the prompt. A second Stop finds it "stopping" again.
    "removed"   it waited in its chat's queue, and was taken out of it.
    "hermes_has_it"  an adopted /steer still waiting: Hermes has its prompt
                already, so it can be stopped only once it runs. Or a turn
                that /steer was queued behind, still running: Hermes's cancel
                reaches only the steer now (F2b, round 16).
    "finished"  it has ended (a Stop that raced its end changes nothing).
    "hermes_turn"  a turn Hermes started itself (an owner turn, B13): ACP
                cancels only a prompt sent from here, so it isn't stopped.
    "unknown"   no such turn: it expired, or the dashboard restarted.

    Call it on the event loop (route code), like every job table change.
    """
    job = _jobs.get(job_id)
    if job is None:
        return "unknown"
    if job.get("done"):
        return "finished"
    if job.get("owner_turn"):
        return "hermes_turn"
    if job.get("stop_unreachable"):
        # Hermes queued a /steer of it as the session's next prompt, which
        # its cancel would reach instead (_adopt_steer_prompt): the run goes
        # on, and its timeline says why.
        return "hermes_has_it"
    if job.get("state") == "waiting" and not _is_started(job_id):
        if job.get("adopted_prompt") is not None:
            return "hermes_has_it"
        remove_queued_job(job_id, job.get("requested_session_id") or job.get("session_id") or "")
        return "removed"
    stop = _stop_future(job)
    if not stop.done():
        stop.set_result(reason if reason in STOP_REASONS else "user")
        # Every stream on the turn says so (another tab's too), until it ends.
        job["events"].append({"event": "stopping", "data": {"reason": stop.result()}})
        job["wakeup"].set()
    return "stopping"


def _ended_state(job: dict) -> str:
    """How a turn that ran without an error ended: "stopped" once Hermes
    ended its prompt as cancelled (a Stop from here, or Hermes's own, e.g. a
    /stop from another Hermes app), else "completed". A stall's cancel is an
    error (STALLED_TURN_ERROR), never a stop."""
    return "stopped" if job.get("stop_reason") == "cancelled" else "completed"


_STOPPED_SUMMARIES = {
    "user": "Stopped by you",
    "interrupt": "Stopped for your new message",
    "hermes": "Stopped by Hermes",
    "dashboard": "Stopped by the dashboard",
}


def stopped_turn_note(job: dict) -> dict:
    """What a stopped turn says about how it ended (chat_stream's "stopped"
    event): why (*reason*), a short *summary* for its run line, a *message*
    for its output, and *retry* False when it can't be sent again from here."""
    reason = _stop_requested(job) or "hermes"
    outcome = job.get("stop_outcome") or "confirmed"
    if reason == "interrupt":
        message = "Stopped for your new message, which runs next in this chat."
        if outcome == "unconfirmed":
            message += " Hermes hadn't confirmed the stop yet: your new message waits until Hermes ends this run."
    elif reason == "hermes":
        message = ("Hermes ended this run before it finished (a /stop from another Hermes app does that). "
                   "Retry sends the message again.")
    elif reason == "dashboard":
        message = job["stop_message"]
    elif outcome == "before_prompt":
        message = "You stopped this run before Hermes started on it. Retry sends the message again."
    elif outcome == "unconfirmed":
        message = ("You stopped this run. Hermes hadn't confirmed the stop yet, so it may still finish it on "
                   "its own; this chat's next message waits for that. Retry sends the message again.")
    else:
        message = "You stopped this run. Anything Hermes already did stays done; Retry sends the message again."
    note = {"reason": reason, "summary": _STOPPED_SUMMARIES[reason], "message": message}
    return {**note, "retry": False} if job.get("retry") is False else note


def stoppable_chat_job(session_id: str, pending_job: str = "") -> dict | None:
    """The turn a /stop in this chat stops: the one running, else one about
    to (out of the queue already, waiting for the session's last turn to
    wind down). Named as for follow_up_session_id."""
    job = chat_running_job(session_id, pending_job)
    if job is not None:
        return job
    key = chat_queue_key(session_id, pending_job)
    return next((j for j in queued_session_jobs(key) if _is_started(j["job_id"])), None) if key else None


def chat_queue_ready(session_id: str, pending_job: str = "") -> str:
    """The session whose queue a turn sent to this chat now can wait in (see
    chat_queue_key), once that queue exists; "" until then. A turn's queue
    is set up when it starts, and dropped once nothing runs or waits there."""
    key = chat_queue_key(session_id, pending_job)
    return key if key and key in _session_queues else ""


def queue_next_chat_job(text: str, session_id: str, visible_text: str | None = None,
                        plain_text: bool = False, project: str = "") -> str:
    """enqueue_chat_job, for a turn that runs next: ahead of the turns waiting
    in the session whose prompts Hermes doesn't have yet (a message that
    interrupts the running turn, busy_input_mode "interrupt"). Turns already
    started, and an adopted /steer (its prompt is Hermes's), stay ahead. So
    do the turns queued this way before it: a second message sent while
    Hermes still winds the interrupted turn down runs after the first, which
    hasn't started either (CB9, round 17).
    Raises as enqueue_chat_job does."""
    job_id = enqueue_chat_job(text, session_id, visible_text=visible_text,
                              plain_text=plain_text, project=project)
    queue = _session_queues[session_id]
    queue.remove(job_id)
    _jobs[job_id]["queued_next"] = True

    def stays_ahead(queued_id: str) -> bool:
        ahead = _jobs.get(queued_id)
        return (ahead is None or ahead.get("done") or _is_started(queued_id)
                or ahead.get("adopted_prompt") is not None or ahead.get("queued_next"))

    position = 0
    while position < len(queue) and stays_ahead(queue[position]):
        position += 1
    queue.insert(position, job_id)
    return job_id


def get_job(job_id: str) -> dict | None:
    return _jobs.get(job_id)


def on_turn_success(job_id: str, callback: Callable[[], None]) -> None:
    """Run *callback* (in a worker thread) once the job's turn completes
    without error, e.g. to mark the Daily Overview suggestion it ran as done.

    Register it right after start_chat_job(), before the caller next awaits:
    the turn task cannot have finished by then.
    """
    job = _jobs.get(job_id)
    if job is not None:
        job["on_success"] = callback


def _job_session_id(job: dict) -> str:
    """The session a job runs in: the one ACP resolved (a new chat's first
    turn only has that one), else the one it requested."""
    return job.get("session_id") or job.get("requested_session_id") or ""


def assign_handoff(job_id: str, handoff: str) -> None:
    """Name the request the job's turn carries out for another page, e.g. a
    Daily Overview suggestion's hand-off token. Register it right after
    start_chat_job(), like on_turn_success, so no request sees the job
    without it."""
    job = _jobs.get(job_id)
    if job is not None:
        job["handoff"] = handoff


def assign_project_seen(job_id: str, seen_at: float) -> None:
    """When the page the job's message came from read its project: a Retry
    tells by it that the project was deleted since, and that what has its slug
    now is another one (projects.chat_project_gone). Register it as
    assign_handoff."""
    job = _jobs.get(job_id)
    if job is not None:
        job["project_seen"] = seen_at


# The hand-offs whose message is on its way into a busy chat (handoff_starting).
_handoffs_starting: set[str] = set()


@contextlib.contextmanager
def handoff_starting(handoff: str):
    """Count *handoff* ("" for a message that is none) as live while its
    message waits to be let into a busy chat, which can take seconds: no turn
    has it yet (assign_handoff), and it must not be started again meanwhile."""
    if handoff:
        _handoffs_starting.add(handoff)
    try:
        yield
    finally:
        _handoffs_starting.discard(handoff)


def live_handoffs() -> set[str]:
    """The hand-offs (see assign_handoff) whose turn is still running or
    waiting, or on its way into its chat (handoff_starting): a request in
    this set must not be started again.

    Safe to call from a worker thread (the Daily Overview's sync routes).
    """
    # Read before the job table: a hand-off's turn has it before it stops
    # counting as on its way, so one of the two reads always finds it.
    on_their_way = set(_handoffs_starting)
    return on_their_way | {j["handoff"] for j in list(_jobs.values()) if j.get("handoff") and not j.get("done")}


def get_jobs() -> dict[str, dict]:
    """Snapshot of all live jobs (redacted — no tool args, env, raw logs).

    Returns a shallow dict keyed by job_id; each entry is a compact card
    suitable for the dashboard running-jobs viewer. Call it on the event
    loop: like a send, it first drops the jobs past their JOB_TTL_S.
    """
    _prune_jobs()
    result: dict[str, dict] = {}
    for jid, j in _jobs.items():
        result[jid] = {
            "job_id": j.get("job_id", jid),
            "state": j.get("state"),
            "session_id": _job_session_id(j),
            "done": j.get("done", False),
            "created": j.get("created", 0),
            # When it ended (_mark_done); None until then.
            "finished": j.get("finished"),
            "error": bool(j.get("error")),
            # Visible prompt only — never raw model_text/tool_args.
            "visible_text": message_label(j.get("visible_text") or j.get("text_in") or "")[:200],
        }
    return result


def get_diagnostics() -> dict:
    """Diagnostics — counts, bridge state, failure summary.

    Redacts any credential-carrying fields; never returns tool args, raw
    env, or full error bodies. Call it on the event loop: like a send, it
    first drops the jobs past their JOB_TTL_S.
    """
    _prune_jobs()
    jobs = _jobs
    total = len(jobs)
    running = sum(1 for j in jobs.values() if j.get("state") == "running")
    waiting = sum(1 for j in jobs.values() if j.get("state") == "waiting")
    failed = sum(1 for j in jobs.values() if j.get("state") == "failed")
    error_count = sum(1 for j in jobs.values() if j.get("error"))

    bridge_alive = _bridge is not None and _bridge.alive
    if bridge_alive:
        bridge_state = "connected"
    elif _bridge_lock is not None and _bridge_lock.locked():
        # A turn is starting the child: _get_bridge holds this lock until the
        # handshake is done, and only then is the bridge alive.
        bridge_state = "starting"
    else:
        bridge_state = "not_running"

    # Summarise recent failures, latest to fail first (capped at 5,
    # content-truncated, redacted). A turn that just failed is done once its
    # bridge reset ends: until then, it fails now.
    now = time.monotonic()
    recent_failures: list[dict] = []
    for j in sorted(
        (j for j in jobs.values() if j.get("error")),
        key=lambda j: j.get("finished", now),
        reverse=True,
    ):
        if len(recent_failures) >= 5:
            break
        # Only keep the category, never the raw exception body.
        error_str = str(j["error"])
        category = error_str.split(":")[0] if ":" in error_str else "Error"
        recent_failures.append({
            "job_id": j.get("job_id", ""),
            "category": category[:120],
            "finished": j.get("finished", now),
            "session_id": _job_session_id(j),
        })

    return {
        "jobs_total": total,
        "jobs_running": running,
        "jobs_waiting": waiting,
        "jobs_failed": failed,
        "jobs_error_count": error_count,
        "bridge_alive": bridge_alive,
        # "connected", "starting" (a turn waits on the child's handshake) or
        # "not_running" (the next turn starts it).
        "bridge_state": bridge_state,
        "recent_failures": recent_failures,
    }


# ---- Round 14: commands web chat does in Hermes's place --------------------
# (web_chat_commands.py and slash_commands.py: /queue edit and move, /agents,
# /branch). Each reads or changes the job table: call it on the event loop.


def _queue_fixed(job_id: str) -> str:
    """Why a queued turn stays as it is, or "" when it can still change: its
    prompt is Hermes's already ("sent": an adopted /steer), or it is starting
    ("started": out of the queue, waiting for the session's last turn)."""
    job = _jobs.get(job_id)
    if job is None or job.get("done") or job.get("state") != "waiting":
        return "gone"
    if job.get("adopted_prompt") is not None:
        return "sent"
    if _is_started(job_id):
        return "started"
    return ""


def edit_queued_job(job_id: str, session_id: str, text: str) -> str:
    """`/queue edit`: the waiting turn *job_id* sends *text* instead, from its
    place in *session_id*'s queue. A project chat's message keeps the project
    context it was queued with. Returns "edited", or why not: "gone", "sent",
    "started" (see _queue_fixed) or "handoff" (it runs a Daily Overview
    suggestion, which runs as it was suggested)."""
    if job_id not in (_session_queues.get(session_id) or []):
        return "gone"
    fixed = _queue_fixed(job_id)
    if fixed:
        return fixed
    job = _jobs[job_id]
    if job.get("handoff"):
        return "handoff"
    from app.services.projects import PROJECT_CONTEXT_MARKER, visible_chat_text

    old = job.get("text_in") or ""
    context = old.split(PROJECT_CONTEXT_MARKER, 1)[0] if job.get("project") and PROJECT_CONTEXT_MARKER in old else None
    # The files sent with the message stay with it, whatever it says now.
    text = carry_attachments(text, job.get("visible_text") or "")
    job["text_in"] = with_file_note(apply_project_chat_context(text, context))
    job["visible_text"] = text
    # A queued command edited into a message is a message now.
    job["plain_text"] = False
    # The chat's other tabs learn the new words from the turn's stream.
    job.setdefault("events", []).append({"event": "user_text", "data": {"text": visible_chat_text(text)}})
    if job.get("wakeup") is not None:
        job["wakeup"].set()
    return "edited"


def move_queued_job(session_id: str, source: int, destination: int) -> str:
    """`/queue move`: the turn waiting as number *source* in *session_id*'s
    queue (1 is the next to run, as /queue list numbers them) waits as number
    *destination*; the ones between shift by one. Turns that stay ahead
    (an adopted /steer, one starting: _queue_fixed) neither move nor are
    passed. Returns "moved", "out_of_range" or "fixed"."""
    queue = _session_queues.get(session_id) or []
    waiting = [jid for jid in queue if (_jobs.get(jid) or {}).get("state") == "waiting"]
    if not (1 <= source <= len(waiting) and 1 <= destination <= len(waiting)):
        return "out_of_range"
    moving, target = waiting[source - 1], waiting[destination - 1]
    if _queue_fixed(moving) or _queue_fixed(target):
        return "fixed"
    reordered = [jid for jid in waiting if jid != moving]
    reordered.insert(destination - 1, moving)
    # The waiting turns take the new order in the places they hold; a turn
    # that runs from the head of the queue keeps its place.
    slots = [index for index, jid in enumerate(queue) if jid in set(waiting)]
    for slot, jid in zip(slots, reordered):
        queue[slot] = jid
    return "moved"


def chat_turns_in_flight() -> list[dict]:
    """The turns this dashboard runs or has queued, in every chat, oldest
    first (/agents): job_id, state ("running", "approval" or "waiting"), the
    session it runs in ("" for a new chat's first turn that has none yet) and
    the one the session list shows it by, what was sent, and when it started
    (wall clock; None for one still waiting)."""
    turns = []
    for job in sorted(list(_jobs.values()), key=lambda j: j.get("created", 0)):
        if job.get("done") or job.get("state") not in ("running", "waiting"):
            continue
        session_id = job.get("session_id") or job.get("requested_session_id") or ""
        state = job["state"]
        if state == "running" and job.get("approvals_pending"):
            state = "approval"
        turns.append({
            "job_id": job["job_id"],
            "state": state,
            "session_id": session_id,
            "listed_as": job.get("hermes_session_id") or session_id,
            "visible_text": job.get("visible_text") or job.get("text_in") or "",
            "started_at": job.get("started_at") if job["state"] == "running" else None,
        })
    return turns


class ForkRefused(Exception):
    """A /branch that didn't fork: the message says why, for the chat."""


FORK_TITLE_TIMEOUT_S = 20.0


def _fork_refusal(error: BaseException) -> str:
    if getattr(error, "code", None) == -32601:
        # acp: method not found. An older Hermes's ACP has no session/fork.
        return ("This Hermes can't fork a chat over its connection to web chat (its ACP has no "
                "session/fork). Update Hermes, or use /branch in the Hermes CLI.")
    code = failure_code(error)
    if code == "not_found":
        return "Hermes won't hand this chat's session to web chat, so it can't branch it."
    if code == "runtime_coordination_required":
        return ("Hermes can't branch this chat from web chat: its session uses another app's MCP "
                "servers. Branch it from that app.")
    failure = turn_failure(error, "/branch")
    if failure is not None:
        return failure.message
    return f"Hermes couldn't branch this chat ({type(error).__name__})."


async def fork_chat_session(session_id: str, title: str = "") -> dict:
    """/branch: fork *session_id* over ACP session/fork. Hermes v0.23's
    gateway runs its "branch" mutation: a new session of its own with a copy
    of the transcript, titled "<title> #2" (the next in the parent's
    lineage). With *title*, it is then named that (ACP's /title route).

    Hermes branches only an idle session (require_idle), so a chat with a
    turn running or queued here is refused first; the fork holds the
    session's turn lock, so no turn of this chat starts meanwhile. Returns
    {"session_id": the fork's id, "titled": None (no title asked), True, or
    False (Hermes didn't take it)}. Raises ForkRefused.
    """
    from acp.schema import TextContentBlock

    if _session_busy(session_id):
        raise ForkRefused("busy")
    async with _session_turn_lock(session_id):
        bridge = await _get_bridge()
        conn = bridge.conn
        try:
            # Hermes branches an idle session only: one a stopped turn left
            # running is waited on as long as a session setup is.
            await asyncio.wait_for(bridge.client.wait_for_unfinished(session_id),
                                   timeout=SESSION_SETUP_TIMEOUT_S)
            if not bridge.client.is_loaded(conn, session_id):
                # Forked by the id the chat prompts it with, as a turn does.
                resp = await asyncio.wait_for(
                    conn.resume_session(cwd=str(Path.home()), session_id=session_id),
                    timeout=SESSION_SETUP_TIMEOUT_S,
                )
                # The history the resume replays runs first, as for a turn:
                # loaded, with no turn on it, a replay would read as a run
                # Hermes started itself (F1, round 16).
                await _settle_session_updates(conn)
                tip = _compression_tip(resp)
                bridge.client.mark_loaded(conn, session_id, tip or session_id)
            fork = await asyncio.wait_for(
                conn.fork_session(cwd=str(Path.home()), session_id=session_id),
                timeout=SESSION_SETUP_TIMEOUT_S,
            )
            child = fork.session_id
            # Hermes holds the fork from now on: its first turn needs no resume.
            bridge.client.mark_loaded(conn, child, child)
            await _settle_session_updates(conn)
        except asyncio.TimeoutError:
            logger.warning("Hermes didn't answer a fork of session %s in time", session_id, exc_info=True)
            raise ForkRefused("Hermes didn't answer in time, so the chat wasn't branched. Try again.") from None
        except Exception as e:
            logger.warning("Hermes didn't fork session %s", session_id, exc_info=True)
            raise ForkRefused(_fork_refusal(e)) from None
    titled = None
    if title:
        try:
            # Hermes's answer ("Session title set: …") goes to no turn.
            result = await asyncio.wait_for(
                conn.prompt(prompt=[TextContentBlock(type="text", text=f"/title {title}")], session_id=child),
                timeout=FORK_TITLE_TIMEOUT_S,
            )
            titled = getattr(result, "stop_reason", "end_turn") == "end_turn"
        except Exception:
            logger.warning("Hermes didn't title the fork %s of session %s", child, session_id, exc_info=True)
            titled = False
        with contextlib.suppress(Exception):
            await _settle_session_updates(conn)
    return {"session_id": child, "titled": titled}
