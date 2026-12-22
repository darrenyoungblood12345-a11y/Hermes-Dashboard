"""Async permission coordination between ACP chat turns and dashboard routes.

Hermes asks the chat two kinds of things (acp_adapter/gateway_server.py):
- approvals (a command, a file edit, a guarded model switch): a permission
  request, which Hermes waits on for `approvals.timeout`;
- questions from its clarify tool: an `elicitation/create` form when the
  client says it renders forms (the dashboard does, see chat.py), else a
  permission request whose options are the choices plus Skip, its tool call
  "clarify-<prompt id>". Hermes waits on a question for `agent.clarify_timeout`
  (tools/clarify_gateway.py resolve_clarify_timeout), 600 s on the first install, where
  approvals wait 60: a question card that expired with the approvals' clock
  was answered Skip after a minute (M3, round 12).
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

from app.config import load_config_yaml
from app.services.chat import list_number
from app.services.chat_events import serialize_permission_request, serialize_question_request
from app.services.chat_redaction import redact_sensitive_text

_PERSISTENT_REJECTION_MARKERS = {"reject_always", "deny_always"}
_MAX_TERMINAL_REQUESTS = 512
_JOB_CANCELLED = object()
# Hermes bounds its wait for an ACP permission answer by `approvals.timeout`
# (acp_adapter/permissions.py await_permission) and then blocks the tool on its
# own as "timed out without user response", without telling the client. Mirror
# its parsing so the card expires first.
_HERMES_DEFAULT_APPROVAL_TIMEOUT_S = 300
_HERMES_MAX_APPROVAL_TIMEOUT_S = 365 * 24 * 3600  # Hermes clamps to ~1 year
_EXPIRY_MARGIN_S = 5.0
_HERMES_TIMEOUT_GRACE_S = 2.0
# Why a card closed before anyone answered it, when it wasn't Hermes's own
# timeout: its run ended, or the request did.
_RUN_FAILED_REASON = "This request is no longer actionable because the Hermes run failed."
_RUN_ENDED_REASON = "This request closed when the Hermes run ended."
_RUN_STOPPED_REASON = "This request closed when the run was stopped."
_REQUEST_CLOSED_REASON = "Hermes closed this request before it was answered."
# A card of a run Hermes started itself, which a message sent from the chat
# took over (chat._take_over_owner_turn): Hermes still waits on it.
_MOVED_REASON = "Moved to the message that took over this run: answer it there."


def hermes_approval_timeout_s() -> int:
    """Hermes's `approvals.timeout`, coerced the way Hermes reads it."""
    approvals = load_config_yaml().get("approvals")
    if not isinstance(approvals, dict):
        return _HERMES_DEFAULT_APPROVAL_TIMEOUT_S
    try:
        timeout = int(approvals.get("timeout", _HERMES_DEFAULT_APPROVAL_TIMEOUT_S))
    except (TypeError, ValueError, OverflowError):
        return _HERMES_DEFAULT_APPROVAL_TIMEOUT_S
    return min(timeout, _HERMES_MAX_APPROVAL_TIMEOUT_S)


def approval_expiry_s() -> float:
    """How long a card stays answerable: a margin inside Hermes's own window,
    so an answer is never accepted after Hermes has already given up."""
    timeout = hermes_approval_timeout_s()
    return max(0.0, timeout - _EXPIRY_MARGIN_S, timeout / 2)


def approval_reply_deadline_s() -> float:
    """When an expired card's request is answered: just after Hermes's own
    wait has run out. Hermes reads any earlier answer as the user's "deny"
    ("User denied this command"); past its deadline it reports the timeout
    the card shows, and it drops the late answer."""
    return max(0.0, hermes_approval_timeout_s() + _HERMES_TIMEOUT_GRACE_S)


_HERMES_DEFAULT_CLARIFY_TIMEOUT_S = 90


def hermes_clarify_timeout_s() -> int | None:
    """How long Hermes waits on a question (tools/clarify_gateway.py
    resolve_clarify_timeout): a legacy top-level `clarify.timeout` when set,
    else `agent.clarify_timeout`, else 90 s. None when it waits as long as it
    takes (0 or less)."""
    config = load_config_yaml()
    legacy = config.get("clarify") if isinstance(config.get("clarify"), dict) else {}
    raw = legacy.get("timeout")
    if raw is None:
        agent = config.get("agent") if isinstance(config.get("agent"), dict) else {}
        raw = agent.get("clarify_timeout", _HERMES_DEFAULT_CLARIFY_TIMEOUT_S)
    try:
        timeout = int(raw)
    except (TypeError, ValueError, OverflowError):
        timeout = _HERMES_DEFAULT_CLARIFY_TIMEOUT_S
    return min(timeout, _HERMES_MAX_APPROVAL_TIMEOUT_S) if timeout > 0 else None


def question_expiry_s() -> float | None:
    """How long a question card stays answerable (None: until its run ends),
    with the approvals' margin inside Hermes's own wait."""
    timeout = hermes_clarify_timeout_s()
    return None if timeout is None else max(0.0, timeout - _EXPIRY_MARGIN_S, timeout / 2)


def question_reply_deadline_s() -> float | None:
    """When an expired question is answered: just after Hermes stopped waiting
    on it ("[user did not respond within Xm]"). Any answer sooner is a Skip."""
    timeout = hermes_clarify_timeout_s()
    return None if timeout is None else timeout + _HERMES_TIMEOUT_GRACE_S


def is_clarify_card(tool_call: Any) -> bool:
    """A permission request that is Hermes's clarify question
    (acp_adapter/elicitation.py build_clarify_permission)."""
    return str(getattr(tool_call, "tool_call_id", "") or "").startswith("clarify-")


# The longest typed answer a question takes.
MAX_ANSWER_CHARS = 4000
# What a question's answer is chosen with, besides its choices (choice-N).
SKIP_OPTION = "skip"
ANSWER_OPTION = "answer"


@dataclass
class _Question:
    """What a question takes: its *choices*, a typed answer (*free_text*), or
    several of its choices at once (*multi*)."""
    choices: list[str]
    free_text: bool = False
    multi: bool = False

    def _choice_index(self, option_id: str) -> int | None:
        """The choice "choice-N" names, if it is one of this question's."""
        index = list_number(option_id.removeprefix("choice-")) if option_id.startswith("choice-") else None
        return index if index is not None and index < len(self.choices) else None

    def answer(self, option_id: str, answer: str) -> str | list[str] | None:
        """The answer *option_id* (and the typed *answer*) give, "" for Skip,
        None if they don't answer this question.

        Several choices come as a JSON list of their option ids ("choice-N"):
        the card shows a cleaned copy of each (chat_events: stripped, redacted,
        cut short), which may not be Hermes's text (F5, round 16). A list of
        the choices' own texts, as an older chat.js sends, is taken too."""
        if option_id == SKIP_OPTION:
            return ""
        if option_id.startswith("choice-") and not self.multi:
            index = self._choice_index(option_id)
            return None if index is None else self.choices[index]
        if option_id != ANSWER_OPTION:
            return None
        if self.multi:
            try:
                picked = json.loads(answer)
            except (ValueError, RecursionError):
                # No JSON, or JSON nested deeper than json reads (no ValueError).
                return None
            if not isinstance(picked, list) or not picked or not all(isinstance(item, str) for item in picked):
                return None
            indexes = [self._choice_index(item) for item in picked]
            if None not in indexes:
                return [self.choices[index] for index in sorted(set(indexes))]
            if any(item not in self.choices for item in picked):
                return None
            return [choice for choice in self.choices if choice in picked]
        text = answer.strip()
        if not self.free_text or not text or len(text) > MAX_ANSWER_CHARS:
            return None
        return text


def question_from_schema(params: Any) -> tuple[str, _Question] | None:
    """The question an `elicitation/create` request asks, as Hermes builds it
    (acp_adapter/elicitation.py build_clarify_elicitation): one "answer"
    property, a string, one of an enum, or an array of the enum's items."""
    if not isinstance(params, dict):
        return None
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    answer = properties.get("answer") if isinstance(properties, dict) else None
    if not isinstance(answer, dict):
        return None
    message = str(params.get("message") or "")
    if answer.get("type") == "array":
        items = answer.get("items") if isinstance(answer.get("items"), dict) else {}
        choices = [str(choice) for choice in items.get("enum") or []]
        return (message, _Question(choices, multi=True)) if choices else None
    if answer.get("type") != "string":
        return None
    choices = [str(choice) for choice in answer.get("enum") or []]
    return message, _Question(choices, free_text=not choices)


@dataclass
class _PendingPermission:
    future: asyncio.Future
    options: dict[str, Any]
    job: dict
    closed: bool = False
    # Set for a question (see _Question); None for an approval.
    question: _Question | None = field(default=None)
    # A question asked as a form (elicitation/create): it is answered with
    # the answer itself, not one of the request's option ids.
    form: bool = False
    # The card's permission_request event, shown again by a run it moves to.
    event: dict | None = None


class PermissionBroker:
    """Hold live ACP permission requests until the dashboard resolves them."""

    def __init__(self) -> None:
        self._pending: dict[str, _PendingPermission] = {}
        self._terminal: dict[str, str] = {}

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def _remember_terminal(self, request_id: str, status: str) -> None:
        """Keep bounded tombstones so late/double decisions get a clear status."""
        self._terminal[request_id] = status
        while len(self._terminal) > _MAX_TERMINAL_REQUESTS:
            self._terminal.pop(next(iter(self._terminal)))

    def _close(
        self,
        request_id: str,
        pending: _PendingPermission,
        state: str = "expired",
        reason: str = "",
    ) -> None:
        """Close a card no decision can reach any more, once: "expired" as
        Hermes's own wait for an answer runs out, "cancelled" (with why) when
        the run or the request ends first."""
        if pending.closed:
            return
        pending.closed = True
        # A late click is answered as for an expired card (410).
        self._remember_terminal(request_id, "expired")
        data = {"id": request_id, "state": state}
        if reason:
            data["reason"] = reason
        pending.job["events"].append({"event": "permission_resolved", "data": data})
        pending.job["wakeup"].set()

    def cancel_job(self, job: dict, stopped: bool = False) -> int:
        """Fail closed every unresolved approval owned by a terminal chat job,
        or by one being *stopped* (chat.request_stop): Hermes gets "cancelled"
        for each, so none of their tools runs."""
        if stopped:
            reason = _RUN_STOPPED_REASON
        else:
            reason = _RUN_FAILED_REASON if job.get("error") else _RUN_ENDED_REASON
        cancelled = 0
        for request_id, pending in list(self._pending.items()):
            if pending.job is not job:
                continue
            if pending.future.done():
                continue
            self._close(request_id, pending, "cancelled", reason)
            pending.future.set_result(_JOB_CANCELLED)
            cancelled += 1
        return cancelled

    async def request(
        self,
        session_id: str,
        job: dict | None,
        tool_call: Any,
        options: Any,
    ) -> RequestPermissionResponse:
        if job is None:
            return RequestPermissionResponse(
                outcome=DeniedOutcome(outcome="cancelled")
            )

        selectable = {
            str(getattr(option, "option_id", "") or ""): option
            for option in (options or [])
            if str(getattr(option, "option_id", "") or "")
            not in _PERSISTENT_REJECTION_MARKERS
            and str(getattr(option, "kind", "") or "")
            not in _PERSISTENT_REJECTION_MARKERS
        }
        if not selectable:
            return RequestPermissionResponse(
                outcome=DeniedOutcome(outcome="cancelled")
            )
        request_id = secrets.token_urlsafe(24)
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        question = None
        if is_clarify_card(tool_call):
            # Hermes's question as a card: its choices, then Skip. It waits
            # on it for its clarify timeout, not the approvals' one.
            question = _Question([
                str(getattr(option, "name", "") or option_id)
                for option_id, option in selectable.items() if option_id.startswith("choice-")
            ])
            expiry, reply_after = question_expiry_s(), question_reply_deadline_s()
            event = serialize_question_request(
                request_id, str(getattr(tool_call, "title", "") or ""), question.choices,
                free_text=False, multi=False,
                tool_call_id=str(getattr(tool_call, "tool_call_id", "") or ""),
            )
        else:
            expiry, reply_after = approval_expiry_s(), approval_reply_deadline_s()
            event = serialize_permission_request(request_id, tool_call, selectable.values())
        reply_deadline = None if reply_after is None else loop.time() + reply_after
        pending = _PendingPermission(
            future=future,
            options=selectable,
            job=job,
            question=question,
            event=event,
        )
        self._pending[request_id] = pending
        job["events"].append(event)
        job["wakeup"].set()
        self._hold(pending)

        option_id = await self._decision(request_id, pending, expiry, reply_deadline)
        if option_id is None:
            return RequestPermissionResponse(
                outcome=DeniedOutcome(outcome="cancelled")
            )
        option = selectable[option_id]
        option_kind = str(getattr(option, "kind", "") or "")
        option_name = redact_sensitive_text(
            str(getattr(option, "name", "") or option_id)
        ).strip()[:240]
        if question is not None:
            state = "skipped" if option_id == SKIP_OPTION else "answered"
        else:
            state = "denied" if option_kind == "reject_once" else "allowed"
        # The run the card is in now (it may have moved: move_job).
        self._resolved(pending.job, request_id, state, option_id, option_name)
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=option_id)
        )

    async def request_question(self, job: dict | None, params: Any) -> dict | None:
        """Ask the user an `elicitation/create` question from Hermes's clarify
        tool (see question_from_schema), and give Hermes the answer as it
        reads one (acp_adapter/elicitation.py elicited_answer): "accept" with
        the answer, "decline" for Skip, "cancel" once the question expired or
        its run ended, which Hermes reads as Skip too. None when there is
        nobody here to ask (no run takes the session's questions) or no
        question Hermes would ask: the caller gives Hermes no answer then, so
        the question stays for its other apps."""
        parsed = question_from_schema(params)
        if job is None or parsed is None:
            return None
        message, question = parsed
        request_id = secrets.token_urlsafe(24)
        loop = asyncio.get_running_loop()
        reply_after = question_reply_deadline_s()
        reply_deadline = None if reply_after is None else loop.time() + reply_after
        pending = _PendingPermission(
            future=loop.create_future(), options={}, job=job, question=question, form=True,
            event=serialize_question_request(
                request_id, message, question.choices, question.free_text, question.multi,
            ),
        )
        self._pending[request_id] = pending
        job["events"].append(pending.event)
        job["wakeup"].set()
        self._hold(pending)

        decision = await self._decision(request_id, pending, question_expiry_s(), reply_deadline)
        if decision is None:
            return {"action": "cancel"}
        option_id, answer = decision
        shown = ", ".join(answer) if isinstance(answer, list) else answer
        skipped = option_id == SKIP_OPTION
        self._resolved(pending.job, request_id, "skipped" if skipped else "answered", option_id,
                       "Skip" if skipped else redact_sensitive_text(shown).strip()[:240])
        if skipped:
            return {"action": "decline"}
        return {"action": "accept", "content": {"answer": answer}}

    async def _decision(self, request_id: str, pending: _PendingPermission,
                        expiry: float | None, reply_deadline: float | None):
        """What the user decided on *pending*: what resolve() took (an option
        id, or for a form question (option id, answer)), or None once the
        card expired or its run ended. *expiry* None: it never expires.

        An expired card is answered (None) only at *reply_deadline* (loop
        time), just after Hermes's own wait, unless its run ends first: any
        answer sooner reaches Hermes as the user's denial, or Skip."""
        loop = asyncio.get_running_loop()
        future = pending.future
        try:
            # asyncio.wait leaves the future alone on a timeout: a decision
            # made as the card expires still counts, and cancel_job can still
            # release an expired request.
            await asyncio.wait({future}, timeout=expiry)
            if not future.done():
                # Close the card a margin before Hermes gives up, so a late
                # click is refused instead of reported "allowed" for a tool
                # that never ran.
                self._close(request_id, pending)
                # But leave the answer to Hermes's own timeout unless the run
                # ends first: any answer sooner reaches Hermes as a user denial.
                wait = None if reply_deadline is None else max(0.0, reply_deadline - loop.time())
                await asyncio.wait({future}, timeout=wait)
                return None
            decision = future.result()
            return None if decision is _JOB_CANCELLED else decision
        except asyncio.CancelledError:
            # The ACP connection closed under the request (it cancels the
            # requests it was still handling), or Hermes withdrew it.
            self._close(request_id, pending, "cancelled", _REQUEST_CLOSED_REASON)
            raise
        finally:
            self._pending.pop(request_id, None)
            self._release(pending)

    @staticmethod
    def _hold(pending: _PendingPermission) -> None:
        """The run the card shows in waits on the user: its idle clock stops
        (chat._prompt_until_stalled) until the card is answered."""
        pending.job["approvals_pending"] = pending.job.get("approvals_pending", 0) + 1

    @staticmethod
    def _release(pending: _PendingPermission) -> None:
        job = pending.job
        job["approvals_pending"] = job.get("approvals_pending", 1) - 1
        job["last_activity"] = time.monotonic()

    def move_job(self, old: dict, new: dict) -> int:
        """Move the approval cards still open in the run *old* to the run
        *new*, which takes its session over (chat._take_over_owner_turn).
        Closed with *old*, an approval would be answered "cancelled", which
        Hermes's gateway takes as no answer: it would go on waiting on it,
        with no card left, and run *new*'s prompt only after (F7, round 16).
        Each shows in *new* from now on, is answered there and counts in its
        approvals_pending; *old*'s copy says where it went. A question stays:
        closed, it is the Skip Hermes's own apps send when the user writes
        instead of answering. Returns how many moved."""
        moved = 0
        for request_id, pending in list(self._pending.items()):
            if (pending.job is not old or pending.closed or pending.future.done()
                    or pending.question is not None):
                continue
            self._release(pending)
            old["events"].append({"event": "permission_resolved", "data": {
                "id": request_id, "state": "cancelled", "reason": _MOVED_REASON}})
            old["wakeup"].set()
            pending.job = new
            self._hold(pending)
            if pending.event is not None:
                new["events"].append(pending.event)
                new["wakeup"].set()
            moved += 1
        return moved

    def _resolved(self, job: dict, request_id: str, state: str, option_id: str, option_name: str) -> None:
        job["events"].append({
            "event": "permission_resolved",
            "data": {
                "id": request_id,
                "state": state,
                "option_id": option_id,
                "option_name": option_name,
            },
        })
        job["wakeup"].set()
        self._remember_terminal(request_id, "duplicate")

    def open_cards(self, jobs: list[dict]) -> list[dict]:
        """The cards of the runs *jobs* that wait on the user, oldest first:
        {"id", "title", "options" (the card's [{"id", "kind", "name"}]),
        "question" (True for a question Hermes asks, which takes an answer,
        not a decision)}. What they show is the card's own (redacted) event."""
        cards = []
        for request_id, pending in list(self._pending.items()):
            if pending.closed or pending.future.done() or not any(pending.job is job for job in jobs):
                continue
            data = (pending.event or {}).get("data") or {}
            cards.append({
                "id": request_id,
                "title": str(data.get("title") or ""),
                "options": [dict(option) for option in data.get("options") or []],
                "question": pending.question is not None,
            })
        return cards

    async def resolve(self, request_id: str, option_id: str, answer: str = "") -> str:
        """Take the user's decision on a card: *option_id*, and for a question
        asked as a form, the typed *answer* (option "answer"; several choices
        as a JSON list)."""
        pending = self._pending.get(request_id)
        if pending is None:
            return self._terminal.get(request_id, "unknown")
        if pending.closed:
            return "expired"
        if pending.future.done():
            return "duplicate"
        stop = pending.job.get("stop")
        if stop is not None and stop.done() and not pending.job.get("stop_unreachable"):
            # The user stopped this run (chat.request_stop): its cards close
            # once the cancel is out, and no tool may start on an answer
            # until then. Not "expired": a stop that turns out not to reach
            # the run leaves the card waiting, and it must take an answer.
            return "invalid_option"
        if pending.form:
            value = pending.question.answer(option_id, answer)
            if value is None:
                return "invalid_option"
            pending.future.set_result((option_id, value))
            return "resolved"
        if option_id not in pending.options:
            return "invalid_option"
        pending.future.set_result(option_id)
        return "resolved"


permission_broker = PermissionBroker()


def _chat_runs(session_id: str, pending_job: str) -> list[dict]:
    """The runs in the chat a send names (its session, or the job of its
    first turn): the turn running there, and a run Hermes started itself
    there (a /goal continuation, say), whose cards it shows too."""
    from app.services import chat

    runs = [chat.chat_running_job(session_id, pending_job),
            chat.running_owner_job(session_id or chat.chat_queue_key("", pending_job))]
    return [run for run in runs if run is not None]


def open_cards(session_id: str, pending_job: str = "") -> list[dict]:
    """Every card this chat's runs wait on, approvals and questions, oldest
    first (PermissionBroker.open_cards). Call it on the event loop."""
    return permission_broker.open_cards(_chat_runs(session_id, pending_job))


def open_approvals(session_id: str, pending_job: str = "") -> list[dict]:
    """The approval cards this chat's runs wait on, oldest first: what
    /approve and /deny answer, as the cards' buttons do (resolve). Not its
    questions: those take an answer, on their card. Another chat's cards
    are never among them. Call it on the event loop."""
    return [card for card in open_cards(session_id, pending_job) if not card["question"]]
