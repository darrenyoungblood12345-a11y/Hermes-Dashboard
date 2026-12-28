"""Live chat routes: send (HTMX fragment) + stream (SSE)."""
import asyncio
import hashlib
import html
import json
import logging
import re
import time
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app import agents
from app.agent_context import Agent, agent_scope
from app.agent_views import describe
from app.db import StateDbUnavailable
from app.deps import plural, templates
from app.markdown import render_chat_markdown, render_hermes_markdown, render_markdown
from app.services.chat import (
    JOB_TTL_S,
    QueueFull,
    RetryRejected,
    SteerRefused,
    assign_handoff,
    assign_project_seen,
    chat_busy,
    chat_queue_key,
    chat_queue_ready,
    command_of,
    ended_owner_jobs,
    enqueue_chat_job,
    finished_session_jobs,
    follow_up_session_id,
    get_job,
    handoff_starting,
    hermes_busy_input_mode,
    is_refused_session,
    live_handoffs,
    run_totals,
    session_run_states,
    on_turn_success,
    owner_turn_jobs,
    queue_next_chat_job,
    queued_session_jobs,
    request_stop,
    retry_chat_job,
    running_owner_job,
    running_session_job,
    start_chat_job,
    steer_running_turn,
    stoppable_chat_job,
    stopped_turn_note,
)
from app.services import chat_files, chat_reads
from app.services.autosend import is_handoff_text
from app.services.chat_permissions import permission_broker
from app.services.daily_actions import (
    handoff_token,
    is_handoff_prompt,
    is_stored_prompt,
    is_suggestion_done,
    mark_suggestion_done,
    resolve_handoff,
)
from app.services.projects import (
    apply_project_chat_context,
    chat_bubble_text,
    chat_project_gone,
    get_project_chat_context,
    visible_chat_text,
)
from app.services.reasoning import EFFORT_CHOICES, get_reasoning_effort, set_reasoning_effort
from app.services.sessions import (
    MAX_SESSIONS_LISTED,
    SESSIONS_PAGE,
    get_session_label,
    get_session_messages,
    get_session_source,
    is_resumable,
    list_chat_sessions,
)
from app.services import hermes_command_catalog
from app.services.hermes_command_catalog import CommandPolicy, command_policy
from app.services.slash_commands import (
    ACP_PROMPT_COMMANDS,
    QUEUE_REORDER_VERBS,
    confirm_markdown,
    confirmation_token,
    parse_slash_command,
    queue_prompt,
    queue_sync_view,
    run_dashboard_slash_command,
    run_queue_command,
    split_slash_command,
    steer_reply_markdown,
    take_confirmation,
    take_confirmation_payload,
)
from app.services import web_chat_commands

router = APIRouter()
logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_S = 1.0

RETRY_ERRORS = {
    "expired": (410, "This run is no longer available to retry: runs are kept for "
                     f"{JOB_TTL_S // 60} minutes after they end, and not across "
                     "dashboard restarts. Send the message again."),
    "running": (409, "This run is still in progress, so it was not sent again. To "
                     "follow it live, open this chat's session from Past sessions."),
    "not_failed": (409, "This run didn't fail, so it was not sent again. If Hermes "
                        "finished it, its answer is in this chat's session history."),
    # A Retry on this page hides once it is known to be taken, so another one
    # came from another tab, or after its answer was lost: its newer attempt
    # is not in this chat.
    "retried": (409, "This run was already retried, here or in another tab, so it was "
                     "not sent again. Its newer attempt is in this session's history: "
                     "open the session from Past sessions."),
    "refused": (409, "Hermes can't continue this chat's session, so the run was not "
                     "sent again: it would be refused the same way. Start a + New chat "
                     "and send your message there."),
    "not_retryable": (409, "Hermes said this run must not be sent again as it was (its error "
                           "says why), so it was not retried."),
    "busy": (409, "Hermes is still working in this chat and can't queue the retry "
                  "right now. Retry again once the current run finishes."),
    "handoff_running": (409, "This Daily Overview suggestion is running again in another "
                             "chat, so the retry was not sent. Home shows it as Done once "
                             "that run completes."),
    "handoff_done": (409, "This Daily Overview suggestion was done since, in another chat, "
                          "so the retry was not sent: a suggestion runs once. Home shows "
                          "it as Done."),
    # A 503, not a 409: the Retry can work once the dashboard's database
    # answers again. chat.js keeps the turn's Retry, and shows its own note
    # for a 5xx ("… use Retry again in a moment") in place of this one.
    "handoff_unchecked": (503, "The dashboard couldn't check whether this Daily Overview "
                               "suggestion was done since (its database is busy), so the "
                               "retry was not sent. Retry again in a moment."),
}

BUSY_ERROR = (
    "Hermes is still working on your previous message in this chat. Your new "
    "message was not sent — it's still in the box, so send it again once the "
    "current run finishes."
)
# A /queue (or a /steer with no turn left to steer) in a busy chat waits in
# the chat's own queue; these say why it couldn't.
QUEUE_FULL_ERROR = (
    "This chat already has as many messages queued as web chat takes. Your "
    "message was not queued — it's still in the box. Send it again once a "
    "queued one has run, or remove one with /queue rm N."
)
QUEUE_NOT_READY_ERROR = (
    "This chat's first run is still starting, so there is no queue to put your "
    "message in yet. It was not sent — it's still in the box. Send it again in "
    "a moment."
)

# A message sent while this chat's run is in progress (_busy_message) does what
# Hermes's display.busy_input_mode says; its turn says what that was.
BUSY_NOTES = {
    "interrupt": "Your message stopped the run in progress, and runs next (busy_input_mode: interrupt).",
    "interrupt_next": "Your message runs next in this chat, ahead of the messages queued here "
                      "(busy_input_mode: interrupt).",
    "queue": "Hermes is still working on this chat's run, so your message waits in the chat's queue and "
             "runs when that run ends (busy_input_mode: queue).",
    "steer_idle": "No run was in progress to steer, so your message waits in this chat's queue "
                  "(busy_input_mode: steer).",
    "steer_refused": "Hermes didn't take your message as a steer for the run in progress, so it waits in "
                     "this chat's queue instead (busy_input_mode: steer).",
    "steer_own_turn": "This message runs as a turn of its own rather than steering the run in progress, "
                      "so it waits in this chat's queue (busy_input_mode: steer).",
    "steer_next": "Hermes made your message the next one in this chat: it runs once the current run ends "
                  "(busy_input_mode: steer).",
}
# What the turn of a repeated send says (chat_send): its message is in already.
REPEAT_NOTE = "This message had already gone in when you sent it before, so it was not sent twice: this is that run."
BUSY_STEERED_NOTE = (
    "Sent as a steer: Hermes is set to hand a message sent during a run to that run "
    "(`display.busy_input_mode: steer`)."
)
INTERRUPT_NOT_READY_ERROR = (
    "Hermes is stopping this chat's first run for your message, but that run is still "
    "starting. Your message was not sent — it's still in the box. Send it again in a moment."
)
# How long a message sent while a new chat's first run starts waits for that
# run's session (and queue), or, once it was stopped for the message, its end.
BUSY_SEND_WAIT_S = 10.0
BUSY_SEND_POLL_S = 0.05

# /stop in web chat stops the chat's run, as its Stop button does (Hermes's
# own /stop interrupts the agent running in the chat it is sent from).
STOP_COMMAND = "/stop"
STOPPING_MARKDOWN = "\n".join([
    "## Stopping the run in progress",
    "",
    "Hermes is ending this chat's run where it is. Its turn shows **Stopped** once Hermes "
    "has ended it; anything it already did stays done.",
])
# POST /chat/stop (a turn's Stop): what request_stop did, for chat.js.
STOP_REPLIES = {
    "stopping": (200, "Stopping this run…"),
    "removed": (200, "Removed from this chat's queue."),
    "finished": (200, "This run had already ended."),
    "hermes_has_it": (409, "Hermes already has this message (a /steer it made the chat's next message), "
                           "so it can't be taken back now. Stop it once it runs."),
    "hermes_turn": (409, "Hermes started this run itself (a /goal or /loop continuation, a heartbeat, or a "
                         "message queued in Hermes), so the dashboard can't stop it. /goal pause or /loop stop "
                         "end what started it."),
    "unknown": (404, "This run is no longer available here: runs are kept for "
                     f"{JOB_TTL_S // 60} minutes after they end, and not across dashboard restarts."),
}
# A run with a /steer that Hermes queued behind it (request_stop's
# "hermes_has_it" for a running turn): Hermes's cancel would reach the steer.
STOP_UNREACHABLE_REPLY = (
    "Hermes queued your /steer as this chat's next message, so a Stop now would cancel that "
    "message instead of this run. The run goes on; stop it once the steer starts, or let both finish."
)


def _stop_reply(job_id: str, status: str) -> tuple[int, str]:
    """STOP_REPLIES for *status*, worded for the turn it is about."""
    job = get_job(job_id) or {}
    if status == "hermes_has_it" and job.get("stop_unreachable"):
        return 409, STOP_UNREACHABLE_REPLY
    return STOP_REPLIES[status]


def busy_command_error(command: str) -> str:
    """A command Hermes runs only between turns, sent while this chat's turn
    runs (Hermes would answer "can't run mid-turn")."""
    return (
        f"{command} can't run while Hermes is working in this chat: Hermes runs it only "
        "between turns. It was not sent — it's still in the box, so send it again once "
        "the current run finishes, or stop the run first."
    )


# A message's files (chat_send's `attachment`, see chat_files.py).
FILES_MISSING_ERROR = (
    "A file you attached isn't on the dashboard any more (or never finished uploading). "
    "Remove it from the message, attach it again, and send."
)
FILES_WITH_COMMAND_ERROR = (
    "Files go with a message, not a command. Remove the files to run the command, "
    "or send them with a message that doesn't start with \"/\"."
)
HANDOFF_RUNNING_ERROR = (
    "This Daily Overview suggestion is already running in another chat, so it was "
    "not sent again. Home shows it as Done once that run completes."
)
HANDOFF_DONE_ERROR = (
    "This Daily Overview suggestion is already done, so it was not run again: a "
    "suggestion runs once. Home shows it as Done."
)
HANDOFF_CHANGED_ERROR = (
    "This Daily Overview suggestion changed since the page loaded, or its text was "
    "edited here, so it was not run. Home shows the one there now. Your text is still "
    "in the box: to send it as a message of your own, change its first line."
)
HANDOFF_UNNAMED_ERROR = (
    "This is a Daily Overview suggestion, but the chat no longer says which day's, so "
    "it was not run: press Do it on Home. Your text is still in the box: to send it as "
    "a message of your own, change its first line."
)


# Under a message sent from a project's chat whose project is gone
# (chat_project_gone).
PROJECT_GONE_NOTES = {
    "deleted": "This chat's project was deleted, so your message went without its details.",
    "replaced": "This chat's project was deleted and another one has its name now, so your message went without "
                "project details. To chat about the new one, open it from Projects.",
}


def _chat_error(request: Request, message: str, status_code: int,
                clear_daily_action: bool = False):
    """An inline chat error bubble (chat.js swaps marked error responses in).

    A Daily Overview hand-off refused because its suggestion runs or is done
    spends its token, and its prompt leaves the chat box with it
    (X-Chat-Clear-Text): sent again, it would only be refused again. Other
    refusals keep the text.
    """
    headers = {"X-Dashboard-Error": "1"}
    if clear_daily_action:
        headers["X-Chat-Clear-Text"] = "1"
    return templates.TemplateResponse(
        request,
        "partials/chat_error.html",
        {"message": message, "clear_daily_action": clear_daily_action},
        status_code=status_code,
        headers=headers,
    )


def _chat_has_session(session_id: str, pending_job: str) -> bool:
    """Whether the chat a send names has a Hermes session, or a turn that is
    getting it one (see follow_up_session_id)."""
    return bool(session_id) or chat_busy(session_id, pending_job) or bool(chat_queue_key(session_id, pending_job))


# The sends that named themselves (`submission_id`), by that name, so one sent
# again because its answer was lost does not run twice. In memory, as the runs
# are: a send is forgotten JOB_TTL_S after its answer, but never before its
# run is, and a refused or failed one at once.
_submissions: dict[str, dict] = {}
SUBMISSION_ID = re.compile(r"[0-9A-Za-z-]{8,64}")


def _prune_submissions() -> None:
    cutoff = time.monotonic() - JOB_TTL_S
    for name, sent in list(_submissions.items()):
        if sent["answered"] is not None and sent["answered"] < cutoff and get_job(sent["job_id"]) is None:
            del _submissions[name]


@router.post("/chat/send")
async def chat_send(
    request: Request,
    text: str = Form(""),
    session_id: str = Form(""),
    project: str = Form(""),
    pending_job: str = Form(""),
    daily_action: str = Form(""),
    confirm: str = Form(""),
    attachment: list[str] = Form([]),
    submission_id: Annotated[str, Form()] = "",
    project_seen: Annotated[float, Form()] = 0.0,
):
    """Take a message, once: a repeat of a named send gets the first one's
    answer (its run, or that it became a steer), waiting for it if need be.

    It goes by the name alone, also when the repeat comes without the first
    one's project or hand-off: the same words sent again from their chat,
    opened anew, have lost those, and would run twice. So a repeat's turn
    says that it is the first run (REPEAT_NOTE), not a new one."""
    message = (request, text, session_id, project, pending_job, daily_action, confirm, attachment, project_seen)
    if not SUBMISSION_ID.fullmatch(submission_id):
        return await _send_message(*message)
    _prune_submissions()
    sent = _submissions.get(submission_id)
    repeated = sent is not None
    if not repeated:
        # Kept before anything is awaited, and in a task of its own: the
        # message is admitted also when its connection drops meanwhile.
        sent = _submissions[submission_id] = {"answered": None, "job_id": "", "waiting": 0}
        sent["task"] = asyncio.create_task(_send_named(submission_id, sent, message))
        sent["task"].add_done_callback(partial(_log_unheard_failure, sent))
    sent["waiting"] += 1
    try:
        answer = await asyncio.shield(sent["task"])
    finally:
        sent["waiting"] -= 1
    if repeated and sent["job_id"]:
        note = " ".join(filter(None, (REPEAT_NOTE, answer.context.get("busy_note"))))
        return templates.TemplateResponse(
            request, answer.template.name, {**answer.context, "request": request, "busy_note": note},
        )
    # A copy: the middleware may write to the headers of the one it sends.
    copy = Response(answer.body, status_code=answer.status_code)
    copy.raw_headers = list(answer.raw_headers)
    return copy


def _log_unheard_failure(sent: dict, task: asyncio.Task) -> None:
    """Log a named send's exception when no request waits for it any more
    (its connection dropped): nothing else would say it failed."""
    if not sent["waiting"] and not task.cancelled() and task.exception() is not None:
        logger.exception("A chat send failed after its connection dropped", exc_info=task.exception())


async def _send_named(submission_id: str, sent: dict, message: tuple) -> Response:
    """_send_message for a named send: what it took is remembered, and one it
    did not take is forgotten, so it can be sent again."""
    taken = False
    try:
        answer = await _send_message(*message)
        taken = answer.status_code == 200
        return answer
    finally:
        if taken:
            sent["answered"] = time.monotonic()
            sent["job_id"] = getattr(answer, "context", {}).get("job_id") or ""
        else:
            _submissions.pop(submission_id, None)


async def _send_message(
    request: Request, text: str, session_id: str, project: str, pending_job: str,
    daily_action: str, confirm: str, attachment: list[str], project_seen: float,
):
    typed_text = text.strip()
    upload_ids = [upload_id.strip() for upload_id in attachment if upload_id.strip()]
    if not typed_text and not upload_ids:
        # `required` lets whitespace through; don't start an empty turn.
        return Response(status_code=204)
    attachments = []
    if upload_ids:
        if split_slash_command(typed_text) is not None:
            return _chat_error(request, FILES_WITH_COMMAND_ERROR, 409)
        try:
            attachments = await asyncio.to_thread(chat_files.resolve_uploads, upload_ids)
        except chat_files.UnknownUpload:
            return _chat_error(request, FILES_MISSING_ERROR, 409)
    # The files a message carries are named after its text, for Hermes and
    # for every later bubble of it (a queued, retried or reopened turn's).
    visible_text = chat_files.with_attachments(typed_text, attachments)
    # A Daily Overview "Do it" hand-off: the suggestion counts as done only
    # once this turn completes. Only its own prompt is the hand-off (autosend's
    # rule): other text in its chat (a starter, the prompt edited) goes as a
    # plain message, neither marks nor spends the suggestion, and leaves the
    # token in the form for the prompt.
    handoff = await asyncio.to_thread(resolve_handoff, daily_action) if daily_action else None
    token_stands = handoff is not None
    if token_stands and not is_handoff_text(typed_text, handoff[2]):
        handoff, daily_action = None, ""
    if handoff is None and is_handoff_prompt(typed_text):
        if daily_action:
            # Its token names nothing any more: its day was written anew since
            # the page opened. Another day's suggestion with the same words is
            # not the one that was handed over, so it is not looked for.
            return _chat_error(request, HANDOFF_CHANGED_ERROR, 409)
        # A prompt without its token: the chat it was handed to was left for
        # another. As a plain message it could run a done or replaced
        # suggestion, and its words alone can't say which day's it is.
        if await asyncio.to_thread(is_stored_prompt, typed_text):
            return _chat_error(request, HANDOFF_UNNAMED_ERROR, 409)
        if not token_stands:
            return _chat_error(request, HANDOFF_CHANGED_ERROR, 409)
    parsed_command = None
    command_result = None
    policy = None
    project_gone = ""
    if split_slash_command(visible_text) is not None:
        command_result = await asyncio.to_thread(
            run_dashboard_slash_command,
            visible_text,
            base_url=str(request.base_url),
            has_session=_chat_has_session(session_id.strip(), pending_job.strip()),
            confirm=confirm.strip(),
        )
        if command_result is None:
            parsed_command = await asyncio.to_thread(parse_slash_command, visible_text)
            policy = await asyncio.to_thread(command_policy, *parsed_command)
    # /stop (and any alias Hermes gives it: both name the command it resolved
    # to) stops this chat's run, as its Stop button does; never sent to Hermes.
    resolved_command = command_result.command if command_result is not None else (parsed_command or ("",))[0]
    if resolved_command == STOP_COMMAND:
        return _stop_command(request, visible_text, session_id.strip(), pending_job.strip())
    if command_result is not None and command_result.queue_action is not None:
        # `/queue list|edit N|rm N|move A B|clear` reads the chat's queue, here
        # on the loop; an edit or a move updates the waiting bubbles too.
        verb, rest = command_result.queue_action
        queue_key = chat_queue_key(session_id.strip(), pending_job.strip())
        markdown = run_queue_command(verb, rest, queue_key)
        view = queue_sync_view(queue_key) if verb in QUEUE_REORDER_VERBS else None
        return _command_reply(request, visible_text, markdown, view=view)
    if command_result is not None and command_result.chat_action is not None:
        return await _web_chat_command(
            request, visible_text, command_result.chat_action, session_id.strip(), pending_job.strip(),
            confirm.strip(),
        )
    if command_result is not None:
        context = {
            "text": visible_text,
            "html": render_markdown(command_result.markdown),
            "reset_session": command_result.reset_session,
            "model_info": None,
            "model_saved": command_result.model_saved,
            "confirm_token": command_result.confirm_token,
        }
        if command_result.refresh_model:
            from app.services.model import get_model_info

            context["model_info"] = get_model_info()
        return templates.TemplateResponse(request, "partials/chat_command_result.html", context)

    if parsed_command is not None:
        command, args = parsed_command
        if command == "/queue":
            args = queue_prompt(args)
        chat = web_chat_commands.confirm_chat(session_id.strip(), pending_job.strip())
        if policy.confirm and not take_confirmation(confirm.strip(), visible_text, chat=chat):
            # /yolo, an uploading /debug, ...: asked first, sent from the answer's button (in this chat).
            return _command_reply(
                request, visible_text, confirm_markdown(visible_text, policy.confirm),
                confirm_token=confirmation_token(visible_text, chat=chat),
            )
        model_text = f"{command} {args}".rstrip()
        if chat_busy(session_id.strip(), pending_job.strip()):
            if command in ACP_PROMPT_COMMANDS:
                busy_reply = await _busy_prompt_command(
                    request, command, args, visible_text, session_id.strip(), pending_job.strip()
                )
            else:
                busy_reply = _busy_command(
                    request, command, policy, model_text, visible_text,
                    session_id.strip(), pending_job.strip(),
                )
            if busy_reply is not None:
                return busy_reply
        project = ""  # a Hermes command carries no project context
    else:
        # A Daily Overview hand-off goes with no project: the dashboard puts
        # none in its link (daily_actions.chat_handoff_url), so one posted
        # with it came from whoever made the link, and its context stays out
        # of the turn (and of a Retry of it).
        if daily_action:
            project = ""
        # The chat names its project by slug, and its context is built here
        # for each send (and again for a Retry, see retry_chat_job): a task
        # ticked or edited since the page loaded reaches Hermes as it is now,
        # and a deleted project sends no context. Nor does another project made
        # under its slug since the page read it (project_seen): the turn says
        # so, and the chat lets go of it (_turn_reply).
        project_context = None
        if project:
            project_context = await asyncio.to_thread(get_project_chat_context, project, project_seen)
            if project_context is None:
                project_gone = await asyncio.to_thread(chat_project_gone, project, project_seen)
        # A message (never a command) ends with how Hermes hands a file back.
        model_text = chat_files.with_file_note(apply_project_chat_context(visible_text, project_context))
    handoff_key = handoff_token(*handoff) if handoff is not None else ""
    # A suggestion runs once. A refused hand-off spends its token and takes
    # its prompt out of the chat box, so this chat's next message goes out as
    # a plain one, and only if the user types it.
    if handoff is not None and await asyncio.to_thread(is_suggestion_done, *handoff):
        # Done already: its hand-off page was loaded again, or kept open.
        return _chat_error(request, HANDOFF_DONE_ERROR, 409, clear_daily_action=True)
    if handoff_key in live_handoffs():
        # Another hand-off of this suggestion (Do it in a second tab) is still
        # running, or on its way into a busy chat (_busy_message waits).
        return _chat_error(request, HANDOFF_RUNNING_ERROR, 409, clear_daily_action=True)
    try:
        job_id = start_chat_job(
            model_text,
            follow_up_session_id(session_id.strip(), pending_job.strip()),
            visible_text=visible_text,
            # Hermes answers most of its own commands with their own lines;
            # the agent answers a /queue or /steer prompt, a /retry, and the
            # turn a command like /plan starts, in Markdown.
            plain_text=policy is not None and not policy.turn,
            project=project,
        )
    except ValueError:
        # The session already has a turn in flight. A message does what
        # Hermes's busy_input_mode says; a command (and a message the chat
        # can't take now) is refused: the text stays in the input (the
        # request isn't "successful"), so the user can resend it later.
        if parsed_command is None:
            # Until its turn has it (_assign_handoff), the hand-off counts as
            # live by this: a second Do it, or a Retry of it, is refused
            # meanwhile, not run too.
            with handoff_starting(handoff_key):
                return await _busy_message(
                    request, model_text, visible_text, project, session_id.strip(), pending_job.strip(),
                    handoff, daily_action, project_seen, project_gone,
                )
        return _chat_error(request, BUSY_ERROR, 409)
    _assign_handoff(job_id, handoff)
    assign_project_seen(job_id, project_seen)
    # Only a send that carried a hand-off token clears it; other sends (and
    # retries, reopened turns) leave the form alone. Leaving the chat (a past
    # session, "+ New chat", /new, a plan) clears it too.
    return _turn_reply(
        request, visible_text, job_id, clear_daily_action=bool(daily_action),
        reload_history=policy is not None and policy.reload_history, project_gone=project_gone,
    )


def _assign_handoff(job_id: str, handoff: tuple | None) -> None:
    """A Daily Overview hand-off's turn: the suggestion counts as done once it
    completes. Register it before the route next awaits (see on_turn_success)."""
    if handoff is not None:
        assign_handoff(job_id, handoff_token(*handoff))
        on_turn_success(job_id, partial(mark_suggestion_done, *handoff))


def _turn_reply(request: Request, text: str, job_id: str, *, note: str = "",
                clear_daily_action: bool = False, reload_history: bool = False, project_gone: str = ""):
    """The sent message and its turn, which streams from *job_id*; *note*
    says what a message sent into a busy chat did (_busy_message), and
    *project_gone* what became of the project it was about
    (chat_project_gone): the chat is about none from then on."""
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": text,
        "job_id": job_id,
        "busy_note": note,
        "project_gone_note": PROJECT_GONE_NOTES.get(project_gone, ""),
        "clear_daily_action": clear_daily_action,
        # /undo, /retry: Hermes rewinds the session, so the chat reloads its
        # history once the run ends (chat.js reloadAfterHistoryCommand).
        "reload_history": reload_history,
        # A command Hermes answers in its own words (/context, /version):
        # its history never has it, so that reload keeps it on screen.
        "command_turn": _is_command_turn(job_id),
    })


def _is_command_turn(job_id: str) -> bool:
    """Whether *job_id* is a Hermes command answered in Hermes's own words
    (start_chat_job's plain_text), not a turn its session stores."""
    return bool((get_job(job_id) or {}).get("plain_text"))


@router.get("/chat/commands")
async def chat_commands():
    """The slash menu's catalog, once a stale registry is exported again: a
    page rendered with a stale one (data-stale, see main.py) asks for it."""
    await asyncio.to_thread(hermes_command_catalog.wait_for_registry_refresh)
    catalog = await asyncio.to_thread(hermes_command_catalog.get_command_catalog)
    return JSONResponse(catalog, headers={"Cache-Control": "no-store"})


def _command_reply(request: Request, text: str, markdown: str, confirm_token: str = "",
                   view: dict | None = None, confirm_label: str = ""):
    """A command's answer in the chat, as the dashboard's own commands get.
    With *confirm_token*, a button under it sends *text* again, confirmed
    (labelled *confirm_label*, else "Send <text>"). *view*: the links and
    page updates a command web chat does in Hermes's place brings
    (partials/chat_command_view.html); its "after" is Markdown."""
    if view and view.get("after"):
        view = {**view, "after_html": render_markdown(view["after"])}
    return templates.TemplateResponse(request, "partials/chat_command_result.html", {
        "text": text,
        "html": render_markdown(markdown),
        "reset_session": False,
        "model_info": None,
        "model_saved": False,
        "confirm_token": confirm_token,
        "confirm_label": confirm_label,
        "view": view,
    })


async def _web_chat_command(request: Request, text: str, action: tuple[str, str],
                            session_id: str, pending_job: str, confirm: str = ""):
    """A command web chat does in Hermes's place (web_chat_commands.py): its
    answer, or, for one Hermes runs only between turns (/branch) sent while
    this chat's turn runs, why not (the text stays in the box).

    One that needs the user's OK first (its reply's confirm) answers with
    what it will do and a button; the button sends *text* again with a token
    (*confirm*, good once for that text in this chat), and the command then
    runs with confirmed=True and the payload its question bound to the token
    (its reply's confirm_payload, kept here, never in the page)."""
    command, args = action
    chat = web_chat_commands.confirm_chat(session_id, pending_job)
    payload = take_confirmation_payload(confirm, text, chat=chat)
    reply = await web_chat_commands.run_web_chat_command(
        command, args, session_id=session_id, pending_job=pending_job, confirmed=payload is not None,
        payload=payload,
    )
    if reply.busy:
        return _chat_error(request, busy_command_error(command), 409)
    if reply.confirm:
        token = confirmation_token(text, chat=chat, payload=reply.confirm_payload)
        return _command_reply(request, text, reply.markdown, confirm_token=token,
                              view=reply.view, confirm_label=reply.confirm)
    return _command_reply(request, text, reply.markdown, view=reply.view)


def _busy_command(request: Request, command: str, policy: CommandPolicy, model_text: str,
                  visible_text: str, session_id: str, pending_job: str):
    """A Hermes command (other than /steer and /queue) sent while this
    chat's turn runs or turns wait: the reply, or None to send it on now.

    One Hermes runs only between turns (its busy policy "reject", or one web
    chat doesn't know) is refused, and says so. One Hermes runs mid-turn
    waits in the chat's queue behind the turn in progress, like a /queue
    prompt: sent beside the running turn, it would be a second turn Hermes
    admits on the session, and Stop would then cancel that one instead."""
    if policy.busy == "reject":
        return _chat_error(request, busy_command_error(command), 409)
    queue_key = chat_queue_key(session_id, pending_job)
    if not queue_key:
        return _chat_error(request, QUEUE_NOT_READY_ERROR, 409)
    try:
        job_id = enqueue_chat_job(
            model_text, queue_key, visible_text=visible_text, plain_text=not policy.turn
        )
    except QueueFull:
        return _chat_error(request, QUEUE_FULL_ERROR, 409)
    except ValueError:
        # Busy, but between a turn's end and the next one's start: no queue.
        if not chat_busy(session_id, pending_job):
            return None
        return _chat_error(request, QUEUE_NOT_READY_ERROR, 409)
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": visible_text,
        "job_id": job_id,
        "command_turn": _is_command_turn(job_id),
    })


async def _busy_prompt_command(request: Request, command: str, args: str, visible_text: str,
                               session_id: str, pending_job: str):
    """A /steer or /queue sent while this chat's turn runs (or turns wait):
    the reply, or None to send it on as between turns (the chat is idle by
    now). A /steer goes into the running turn; a /queue prompt, and a /steer
    that found no turn running any more (Hermes would run it as the next
    message), waits in the chat's queue behind the turn in progress."""
    if command == "/steer":
        try:
            outcome = await steer_running_turn(session_id, pending_job, args, visible_text)
        except SteerRefused as refused:
            return _chat_error(request, str(refused), 409)
        if outcome is not None and outcome["kind"] == "steered":
            return _command_reply(request, visible_text, steer_reply_markdown(outcome["text"]))
        if outcome is not None:
            return templates.TemplateResponse(request, "partials/chat_send.html", {
                "text": visible_text,
                "job_id": outcome["job_id"],
            })
    if not chat_busy(session_id, pending_job):
        return None
    queue_key = chat_queue_key(session_id, pending_job)
    if not queue_key:
        return _chat_error(request, QUEUE_NOT_READY_ERROR, 409)
    try:
        job_id = enqueue_chat_job(args, queue_key, visible_text=visible_text)
    except QueueFull:
        return _chat_error(request, QUEUE_FULL_ERROR, 409)
    except ValueError:
        # Busy, but between a turn's end and the next one's start: no queue.
        if not chat_busy(session_id, pending_job):
            return None
        return _chat_error(request, QUEUE_NOT_READY_ERROR, 409)
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": visible_text,
        "job_id": job_id,
    })


async def _busy_message(request: Request, model_text: str, visible_text: str, project: str,
                        session_id: str, pending_job: str, handoff: tuple | None, daily_action: str,
                        project_seen: float, project_gone: str):
    """A message (a project chat's or a Daily Overview hand-off's too) sent
    while this chat's run is in progress, or turns wait in its queue: it does
    what Hermes's `display.busy_input_mode` says, as in Hermes's own apps.

    "interrupt" (Hermes's default) stops the running turn, which says it was
    stopped for the message, and the message runs next; "queue" waits behind
    the turns there; "steer" hands the message to the running turn
    (steer_running_turn), and queues it when there is none to steer or Hermes
    turns the steer down. A hand-off, text starting with "/", or a message
    with files is never a steer: it runs as a turn of its own.
    """
    clear = bool(daily_action)
    mode = await asyncio.to_thread(hermes_busy_input_mode)
    note = BUSY_NOTES.get(mode, "")  # a steer's is set below, by what became of it
    if mode == "steer":
        if handoff is not None or visible_text.startswith("/") or chat_files.FILES_HEADER in visible_text:
            note = BUSY_NOTES["steer_own_turn"]
        else:
            try:
                outcome = await steer_running_turn(session_id, pending_job, visible_text, visible_text)
            except SteerRefused:
                outcome, note = None, BUSY_NOTES["steer_refused"]
            else:
                if outcome is None:
                    note = BUSY_NOTES["steer_idle"]
            if outcome is not None and outcome["kind"] == "steered":
                return _command_reply(
                    request, visible_text, f"{steer_reply_markdown(outcome['text'])}\n\n{BUSY_STEERED_NOTE}"
                )
            if outcome is not None:
                return _turn_reply(request, visible_text, outcome["job_id"], note=BUSY_NOTES["steer_next"])
    running = stoppable_chat_job(session_id, pending_job) if mode == "interrupt" else None
    queue_key = chat_queue_ready(session_id, pending_job)
    if not queue_key and chat_busy(session_id, pending_job):
        # A new chat's first run has no session (nor queue) until Hermes has
        # set it up; one stopped for this message may end before that.
        if running is not None:
            request_stop(running["job_id"], "interrupt")
        queue_key = await _chat_queue_when_ready(session_id, pending_job)
    if not queue_key:
        if chat_busy(session_id, pending_job):
            return _chat_error(request, INTERRUPT_NOT_READY_ERROR if running else QUEUE_NOT_READY_ERROR, 409)
        # The chat's run is over by now: the message goes out as between turns.
        try:
            job_id = start_chat_job(
                model_text, follow_up_session_id(session_id, pending_job),
                visible_text=visible_text, project=project,
            )
        except ValueError:
            return _chat_error(request, BUSY_ERROR, 409)
        _assign_handoff(job_id, handoff)
        assign_project_seen(job_id, project_seen)
        note = BUSY_NOTES["interrupt"] if running is not None else ""
        return _turn_reply(request, visible_text, job_id, note=note, clear_daily_action=clear,
                           project_gone=project_gone)
    enqueue = queue_next_chat_job if mode == "interrupt" else enqueue_chat_job
    try:
        job_id = enqueue(model_text, queue_key, visible_text=visible_text, project=project)
    except QueueFull:
        return _chat_error(request, QUEUE_FULL_ERROR, 409)
    _assign_handoff(job_id, handoff)
    assign_project_seen(job_id, project_seen)
    if mode == "interrupt":
        # Queued first, so the run is stopped only for a message that will run.
        stopped = running is not None and request_stop(running["job_id"], "interrupt") == "stopping"
        note = BUSY_NOTES["interrupt" if stopped else "interrupt_next"]
    return _turn_reply(request, visible_text, job_id, note=note, clear_daily_action=clear, project_gone=project_gone)


async def _chat_queue_when_ready(session_id: str, pending_job: str) -> str:
    """The chat's queue once it exists (chat_queue_ready), waiting at most
    BUSY_SEND_WAIT_S while the chat is busy; "" if it never came."""
    deadline = time.monotonic() + BUSY_SEND_WAIT_S
    while chat_busy(session_id, pending_job) and time.monotonic() < deadline:
        queue_key = chat_queue_ready(session_id, pending_job)
        if queue_key:
            return queue_key
        await asyncio.sleep(BUSY_SEND_POLL_S)
    return chat_queue_ready(session_id, pending_job)


def _stop_command(request: Request, text: str, session_id: str, pending_job: str):
    """/stop: stop this chat's run in progress, as its Stop button does
    (request_stop), or say nothing runs."""
    job = stoppable_chat_job(session_id, pending_job)
    if job is None:
        # No turn sent from here; a run Hermes started itself may stream in
        # the chat (B13), and its Stop says why it can't be stopped.
        job = running_owner_job(session_id or chat_queue_key("", pending_job))
    status = request_stop(job["job_id"], "user") if job is not None else "finished"
    if status == "stopping":
        return _command_reply(request, text, STOPPING_MARKDOWN)
    if status in ("hermes_has_it", "hermes_turn"):
        # A run is in progress, but a Stop from here can't reach it.
        return _command_reply(request, text, "## Not stopped\n\n" + _stop_reply(job["job_id"], status)[1])
    lines = [
        "## Nothing is running",
        "",
        "No run is in progress in this chat, so there's nothing to stop.",
    ]
    # The ones `/queue clear` removes: a /steer Hermes made the chat's next
    # message waits here too, but it is Hermes's already.
    queued = sum(1 for waiting in queued_session_jobs(chat_queue_key(session_id, pending_job))
                 if waiting.get("adopted_prompt") is None)
    if queued:
        lines += ["", f"{queued} queued {plural(queued, 'message')} {plural(queued, 'waits', 'wait')} here; "
                      f"`/queue clear` removes {plural(queued, 'it', 'them')}."]
    return _command_reply(request, text, "\n".join(lines))


@router.post("/chat/stop")
async def chat_stop(job_id: str = Form(...)):
    """A turn's Stop: cancel its prompt on its own ACP child and session, or
    take it out of its chat's queue if it still waits there (request_stop).
    Its stream then says how it ended; a second press, or one that races the
    turn's end, changes nothing."""
    status = request_stop(job_id.strip(), "user")
    status_code, message = _stop_reply(job_id.strip(), status)
    return JSONResponse({"status": status, "message": message}, status_code=status_code)


@router.post("/chat/retry")
async def chat_retry(
    request: Request,
    job_id: str = Form(...),
    session_id: str = Form(""),
    pending_job: str = Form(""),
):
    """Send a failed turn's message again, as a new turn in its chat (see
    retry_chat_job: a project's chat gets the project's context as it is now).

    The Retry names its chat like a send does (session_id, or pending_job
    while the chat's newest turn has no session yet): a turn that failed
    before it got a session is retried in the session the chat went on in.
    """
    job = get_job(job_id.strip())
    question = await asyncio.to_thread(_retry_question, job)
    if question and job.get("state") in ("failed", "stopped"):
        # A command web chat asks about first (/yolo, an uploading /debug,
        # --global) asks again: the confirmation it ran with was good once.
        # The answer's button sends it as typed, in this chat.
        text = job["visible_text"]
        chat = web_chat_commands.confirm_chat(session_id.strip(), pending_job.strip())
        return _command_reply(request, text, confirm_markdown(text, question),
                              confirm_token=confirmation_token(text, chat=chat))
    try:
        new_job_id = await retry_chat_job(job_id.strip(), session_id.strip(), pending_job.strip())
    except RetryRejected as rejected:
        status_code, message = RETRY_ERRORS[rejected.reason]
        response = _chat_error(request, message, status_code)
        # chat.js keeps the turn's Retry only when the chat was busy or the
        # check failed (a 409 "busy", or a 503): every other reason turns the
        # run down for good.
        response.headers["X-Retry-Rejected"] = rejected.reason
        return response
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": chat_bubble_text(get_job(new_job_id)["visible_text"]),
        "job_id": new_job_id,
        "command_turn": _is_command_turn(new_job_id),
    })


def _retry_question(job: dict | None) -> str:
    """What a Retry of *job* asks before it sends it again: the question its
    command asks first (command_policy's confirm), "" for any other turn."""
    parsed = parse_slash_command((job or {}).get("visible_text") or "")
    if parsed is None:
        return ""
    command, args = parsed
    if command == "/queue":
        args = queue_prompt(args)
    return command_policy(command, args).confirm


def _reply_html(job_state: dict) -> str:
    """The finished turn's answer as HTML: the text after its last tool call.

    Text before a tool call is narration, shown on the run timeline instead,
    so a turn that ended on a tool call has no answer: "", as its saved
    history shows no final response. That holds when no text came before the
    call either (this model often calls a tool first, without a word).
    Hermes's answer to one of its commands (/context, /version, ...) is
    Markdown too ("🧠 **Context Window**"), and keeps its single line breaks
    as the model's replies do; its "<prompt>" placeholders stay text.
    """
    if job_state.get("owner_end") not in (None, "finished"):
        # A turn Hermes started itself that this view stopped following
        # before it was over: what streamed is no final response.
        return ""
    chunks = job_state["chunks"][job_state.get("reply_start", 0):]
    text = "".join(chunks)
    if not text.strip():
        if any(event.get("event") == "tool_start" for event in job_state.get("events") or []):
            return ""
        text = "(empty response)"
    try:
        # A command whose answer came from the model (/plan, /retry, ...) is not.
        if job_state.get("hermes_reply") or (job_state.get("plain_text") and not job_state.get("model_output")):
            return render_hermes_markdown(text)
        # A file Hermes handed over (MEDIA:/path) is a card with a Download link.
        return chat_files.render_reply(text, render_chat_markdown)
    except Exception:
        # The run is over whatever its answer looks like: the stream must
        # still end, or the browser reconnects to the same failure for good.
        logger.exception("A finished reply could not be rendered; it is shown as plain text")
        return "<p>" + html.escape(text.strip()).replace("\n", "<br>\n") + "</p>"


async def _finished_reply_html(job_state: dict) -> str:
    """_reply_html for a finished turn, rendered once and off the event loop:
    a long reply takes seconds to render, and every stream that (re)connects
    to the turn sends it. Streams that connect while it renders (several tabs
    reconnecting at once) wait for that one render. A stream that goes away
    meanwhile leaves the render running for the others (shield)."""
    render = job_state.get("reply_render")
    if render is None:
        render = job_state["reply_render"] = asyncio.ensure_future(
            asyncio.to_thread(_reply_html, job_state)
        )
    return await asyncio.shield(render)


# Hermes's answer to /undo names the message it took out (acp_adapter/
# gateway_commands.py _rewind: "an editor has no composer to put it back in").
_UNDO_REPLY = re.compile(r"\AUndid \d+ turns? \(\d+ message\(s\)\)\.[ \t]*\nRemoved message: (.*)\Z", re.DOTALL)


def _undo_fill(job_state: dict) -> dict:
    """{"fill": the message an /undo took out}, which chat.js puts back in the
    chat box, as Hermes's own apps do; {} for any other turn. "files" are the
    ones sent with it, to attach again: {id, name, size}, with no id for one
    the dashboard has no more."""
    if command_of(job_state.get("text_in") or "") != "/undo" or job_state.get("error"):
        return {}
    reply = "".join(job_state.get("chunks") or []).strip()
    found = _UNDO_REPLY.match(reply)
    removed = visible_chat_text(found.group(1)).strip() if found else ""
    try:
        files = chat_files.split_user_message(found.group(1))[1] if found else []
    except Exception:
        # The turn's done must go out all the same, or chat.js reconnects forever.
        logger.exception("Couldn't look up the files of an undone message")
        files = []
    if not files:
        return {"fill": removed} if removed else {}
    return {"fill": removed, "files": [{key: file[key] for key in ("id", "name", "size")} for file in files]}


def _seen_up_to(job_state: dict) -> dict:
    """{"seen_at": when the turn ended}: with its reply on screen the chat is
    read up to then (chat_session_seen)."""
    return {"seen_at": job_state["finished_at"]} if job_state.get("finished_at") else {}


def _sse(event: str | None, payload, event_id: int | None = None) -> str:
    data = json.dumps(payload)
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    event_line = f"event: {event}\n" if event else ""
    return f"{id_line}{event_line}data: {data}\n\n"


@router.post("/chat/permissions/{request_id}")
async def resolve_chat_permission(
    request_id: str,
    option_id: str = Form(...),
    answer: str = Form(""),
):
    """Resolve one live ACP permission without echoing its protected payload.
    A question Hermes asked takes a typed *answer* (option "answer")."""
    status = await permission_broker.resolve(request_id, option_id, answer)
    status_codes = {
        "resolved": 200,
        "unknown": 404,
        "expired": 410,
        "duplicate": 409,
        "invalid_option": 422,
    }
    return JSONResponse(
        {"status": status},
        status_code=status_codes.get(status, 404),
    )


@router.get("/chat/stream")
async def chat_stream(request: Request, job: str):
    async def event_source():
        job_state = get_job(job)
        if job_state is None:
            yield _sse("fail", "This chat job has expired — send the message again.")
            return

        try:
            cursor = max(0, int(request.headers.get("last-event-id", "0")))
        except (TypeError, ValueError):
            cursor = 0

        # Each connection owns its cursor. Numbered SSE events let EventSource
        # replay an approval request/resolution after a disconnect instead of
        # consuming it globally before the browser receives it.
        said_queued = False
        while True:
            events = job_state.get("events") or []
            while cursor < len(events):
                item = events[cursor]
                cursor += 1
                yield _sse(item.get("event"), item.get("data"), cursor)

            # Backward compatibility for jobs without structured ACP events.
            if not events:
                chunks = job_state.get("chunks", [])
                while cursor < len(chunks):
                    chunk = chunks[cursor]
                    cursor += 1
                    yield _sse("message", chunk, cursor)

            if job_state["done"]:
                break
            if not said_queued and _in_queue(job_state):
                # All there is until the turn starts: chat.js lets the stream
                # go on this and comes back once the turn has left the queue
                # (chat_session_states). Kept open, every queued turn on
                # screen held one of the browser's six connections, and six
                # of them froze the page. Unnumbered, like a ping: a later
                # stream replays the turn from its start.
                said_queued = True
                yield _sse("queued", True)
            job_state["wakeup"].clear()
            try:
                await asyncio.wait_for(
                    job_state["wakeup"].wait(), timeout=HEARTBEAT_INTERVAL_S
                )
            except asyncio.TimeoutError:
                yield _sse("ping", int(HEARTBEAT_INTERVAL_S))

        events = job_state.get("events") or []
        base_count = len(events) if events else len(job_state.get("chunks", []))
        terminal_id = base_count + 1
        if job_state["error"]:
            if cursor < terminal_id:
                yield _sse(
                    "fail",
                    f"Hermes returned an error: {job_state['error']}",
                    terminal_id,
                )
            return

        if job_state.get("state") == "stopped":
            # Stopped (request_stop): no answer; chat.js keeps what streamed,
            # says why it stopped, and offers Retry.
            if cursor < terminal_id:
                yield _sse(
                    "stopped",
                    {"session_id": job_state["session_id"], **stopped_turn_note(job_state), **_seen_up_to(job_state)},
                    terminal_id,
                )
            return

        if job_state.get("state") == "cancelled":
            # Removed from the chat's queue before it ran (/queue rm, clear):
            # no answer, and no "(empty response)" either.
            cursor = terminal_id
        if cursor < terminal_id:
            reply_html = await _finished_reply_html(job_state)
            # No answer, no final response card (chat.js keeps the run open).
            if reply_html:
                yield _sse("html", reply_html, terminal_id)
            cursor = terminal_id
        done_id = terminal_id + 1
        if cursor < done_id:
            undone = await asyncio.to_thread(_undo_fill, job_state)  # looks its files up on disk
            done = {"session_id": job_state["session_id"], **undone, **_seen_up_to(job_state)}
            if job_state.get("usage"):
                done["usage"] = job_state["usage"]  # the turn's token counts
            if job_state.get("owner_end"):
                # A turn Hermes started itself: why its live view ended (B13).
                done["owner_end"] = job_state["owner_end"]
            yield _sse("done", done, done_id)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/chat/sessions/{session_id}/save")
async def chat_session_save(session_id: str, format: str = "md", filename: str = "", redact: str = ""):
    """/save's download (web_chat_commands.py): the chat's session as Hermes
    stored it, as json, md or html, with credentials scrubbed when *redact*."""
    fmt = web_chat_commands.SAVE_FORMATS.get(format.strip().lower())
    if fmt is None:
        return Response("Unknown format: use json, md or html.", status_code=400, media_type="text/plain")
    exported = await asyncio.to_thread(web_chat_commands.export_session, session_id, fmt, bool(redact.strip()))
    if exported is None:
        return Response("No such session.", status_code=404, media_type="text/plain")
    content, media_type = exported
    name = web_chat_commands.save_filename(session_id, fmt, filename)
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/partials/chat/effort")
def chat_effort_get(request: Request):
    return templates.TemplateResponse(request, "partials/chat_effort.html", {
        "current": get_reasoning_effort(),
        "levels": EFFORT_CHOICES,
        "saved": False,
    })


@router.post("/chat/effort")
def chat_effort_set(request: Request, effort: str = Form(...)):
    try:
        current = set_reasoning_effort(effort)
        saved, error = True, None
    except (ValueError, RuntimeError) as e:
        # The select snaps back to the real setting; say why the change was lost.
        current = get_reasoning_effort()
        saved, error = False, f"not saved: {str(e)[:200]}"
    return templates.TemplateResponse(request, "partials/chat_effort.html", {
        "current": current,
        "levels": EFFORT_CHOICES,
        "saved": saved,
        "action_error": error,
    })


def _listed_count(limit: int) -> int:
    """How many chats Past sessions shows: at least a page, at most
    MAX_SESSIONS_LISTED."""
    return max(SESSIONS_PAGE, min(limit, MAX_SESSIONS_LISTED))


async def _mirror_chat_sessions(request: Request, viewed: Agent, query: str, limit: int):
    """Another agent's chats, read from the mirror's copy: a list to read
    from, on a page of its own (hermes_mirror.html). Nothing of this
    dashboard's own chat state is consulted: its runs, queues and unread
    marks are the local agent's."""
    from app.services import agent_sync

    agent_sync.ensure_fresh(viewed)

    def read() -> list[dict]:
        with agent_scope(viewed):
            return list_chat_sessions(limit + 1, query)

    sessions = await asyncio.to_thread(read)
    return templates.TemplateResponse(request, "partials/mirror_sessions.html", {
        "sessions": sessions[:limit],
        "query": query,
        "limit": limit,
        "next_limit": _listed_count(limit + SESSIONS_PAGE),
        "has_more": len(sessions) > limit and limit < MAX_SESSIONS_LISTED,
        "agent": describe(viewed),
    })


@router.get("/partials/chat/sessions")
async def chat_sessions(request: Request, q: str = "", limit: int = SESSIONS_PAGE, agent: str = ""):
    """Past sessions: the *limit* newest chats, or those a search (*q*) finds.

    One request fills both lists (hermes.html): the side list is its
    target, and the phone's list and the shown count (#chat-sessions-limit,
    which a refresh asks for again, so "Show older chats" sticks) come
    out-of-band. *agent* names a mirror agent whose chats to list instead."""
    query = " ".join(q.split())[:200]
    limit = _listed_count(limit)
    viewed = agents.get_agent(agent)
    if viewed.is_mirror:
        return await _mirror_chat_sessions(request, viewed, query, limit)
    sessions = await asyncio.to_thread(list_chat_sessions, limit + 1, query)
    has_more = len(sessions) > limit and limit < MAX_SESSIONS_LISTED
    sessions = sessions[:limit]
    # A session Hermes refused to resume (is_refused_session) is view-only.
    for session in sessions:
        session["resumable"] = session["resumable"] and not is_refused_session(session["id"])
    # What the list shows as it is rendered, which chat.js compares each state
    # poll with (listOutOfDate), so a list rendered since a change isn't
    # fetched again for it: its list_key (none for a search's results, which
    # the polls don't list) and the chats busy now. _jobs is read on the
    # event loop only (see services/chat.py).
    ids = [s["id"] for s in sessions]
    run_states = session_run_states()
    elsewhere = await asyncio.to_thread(chat_reads.active_elsewhere, [i for i in ids if i not in run_states])
    return templates.TemplateResponse(request, "partials/chat_sessions.html", {
        "sessions": sessions,
        "query": query,
        "limit": limit,
        "next_limit": _listed_count(limit + SESSIONS_PAGE),
        "has_more": has_more,
        "list_key": "" if query else _list_key(sessions),
        "busy": [sid for sid in ids if sid in run_states or sid in elsewhere],
    })


def _list_key(sessions: list[dict]) -> str:
    """Changes whenever the list would show other rows, another order, or
    another title (Hermes titles a chat after its first turn, or a rename)."""
    rows = "\n".join(f"{s['id']}\t{s.get('title') or ''}" for s in sessions)
    return hashlib.sha1(rows.encode()).hexdigest()[:16]


def _in_queue(job: dict | None) -> bool:
    """Whether a turn still waits in its chat's queue: it isn't running, over
    or removed, and isn't being started either (it has its task once the turn
    ahead of it ends, and then only waits for that turn to let the session
    go). Such a turn's stream has nothing to say (chat_stream)."""
    return (job is not None and not job.get("done")
            and job.get("state") == "waiting" and job.get("task") is None)


@router.get("/chat/sessions/state")
async def chat_session_states(session: str = "", since: float = 0.0, chat: str = "",
                              limit: int = SESSIONS_PAGE, queued: str = ""):
    """What each listed chat is doing, for the past-sessions dots and the nav
    badge (chat.js pollSessionStates): "approval", "running" and "queued"
    from this dashboard's turns, "elsewhere" for one running in the CLI, TUI
    or desktop app, and whether a chat used here has a reply not yet seen.

    With *session*: also whether Hermes has finished a turn in it since
    *since* ("finished"). chat.js waits for that to show a chat whose run
    outlived the dashboard's live view (failRun) once Hermes is done.

    With *chat* (the session of the chat on screen): the turns Hermes
    started itself in it ("owner_turns", job ids: one running, or one that
    just ended), which chat.js adds to the chat when it doesn't show them yet
    (B13), and the rows that list it ("chat_rows"): a compressed chat held by
    its first id is listed by its live tip, which chat.js marks open and
    never counts as unread. *limit*: as many chats as Past sessions shows.

    With *queued* (job ids, comma separated: the turns the page shows
    waiting in a queue, which it follows without a stream): the ones that
    have left their queue ("left_queue"), because they run or are about to,
    were removed, are over, or are no longer known here. chat.js opens their
    streams again, which say what became of them."""
    from app.services.sessions import listed_rows_of_chat

    sessions = await asyncio.to_thread(list_chat_sessions, _listed_count(limit))
    ids = [s["id"] for s in sessions]
    # _jobs is read on the event loop only (see services/chat.py).
    run_states = session_run_states()
    totals = run_totals()
    elsewhere = await asyncio.to_thread(chat_reads.active_elsewhere, [i for i in ids if i not in run_states])
    # A chat the dashboard can't continue never lights up as unread, even with
    # a chat_session_reads row an older dashboard wrote for it.
    continuable = [s["id"] for s in sessions if s["resumable"] and not is_refused_session(s["id"])]
    unread = await asyncio.to_thread(chat_reads.unread_sessions, [i for i in continuable if i not in run_states])
    states = {
        sid: {"state": run_states.get(sid) or ("elsewhere" if sid in elsewhere else "idle"), "unread": sid in unread}
        for sid in ids
        if sid in run_states or sid in elsewhere or sid in unread
    }
    body = {
        "list_key": _list_key(sessions),
        "sessions": states,
        "running": totals["running"],
        "approval": totals["approval"],
        "unread": len(unread),
    }
    if session:
        body["finished"] = await asyncio.to_thread(chat_reads.finished_since, session, since)
    if chat:
        body["owner_turns"] = [job["job_id"] for job in owner_turn_jobs(chat)]
        body["chat"] = chat
        body["chat_rows"] = await asyncio.to_thread(listed_rows_of_chat, chat, ids)
    if queued:
        # Read last, with nothing awaited after it: a turn that started
        # during the reads above is told now, not at the next poll.
        body["left_queue"] = [job_id for job_id in queued.split(",") if job_id and not _in_queue(get_job(job_id))]
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


def _is_view_only(session_id: str, source: str | None) -> bool:
    """A session Hermes can't continue from here: a messaging platform's, or
    one its gateway refused to resume. An unknown one (source None) isn't."""
    return source is not None and (not is_resumable(source) or is_refused_session(session_id))


@router.post("/chat/sessions/{session_id}/seen")
async def chat_session_seen(
    session_id: str, at: Annotated[float | None, Form(gt=0, allow_inf_nan=False)] = None,
):
    """The user has looked at this chat's replies up to *at*, the server's
    time of what is on screen (now, without one): chat.js says so once its
    history is on screen, a run on screen ends, or the tab is shown again.
    From then on the chat is tracked for unread replies, unless it is
    view only: those never light up, so it is refused."""
    source = await asyncio.to_thread(get_session_source, session_id)
    if _is_view_only(session_id, source):
        return Response(status_code=409)
    now = time.time()
    await asyncio.to_thread(chat_reads.mark_seen, session_id, now if at is None else min(at, now))
    return Response(status_code=204)


def _name_finished_turns(messages: list[dict], jobs: list[dict]) -> None:
    """Put the job of each finished dashboard turn on its user message.

    A send answered after its chat was left, with the session opened again
    meanwhile, brings a turn the history already shows: chat.js drops it when
    a user message names its job (data-job-id). A turn's message is the first
    one Hermes stored after the turn started, and before the next one did: a
    session runs one turn at a time. *jobs* are in the order they started.
    """
    users = [m for m in messages if m.get("kind") == "user" and m.get("timestamp") is not None]
    for job, next_job in zip(jobs, jobs[1:] + [None]):
        until = next_job["started_at"] if next_job else float("inf")
        message = next((m for m in users if job["started_at"] <= m["timestamp"] < until), None)
        if message is not None:
            message["job_id"] = job["job_id"]


async def _mirror_chat_history(request: Request, viewed: Agent, session_id: str):
    """A chat of another agent's, to read: its history as the mirror's copy
    has it, and nothing that would let it be continued, stopped or retried
    from here (no live turns, no session to send to)."""
    def read() -> tuple[str | None, list[dict]]:
        with agent_scope(viewed):
            try:
                return get_session_source(session_id), get_session_messages(session_id)
            except StateDbUnavailable:
                return None, []

    source, messages = await asyncio.to_thread(read)
    # Always an answer to swap in, also for a chat the copy no longer has:
    # htmx leaves a 404 unswapped, and the click would look dead.
    return templates.TemplateResponse(request, "partials/mirror_transcript.html", {
        "messages": messages,
        "session_id": session_id,
        "found": source is not None or bool(messages),
        "agent": describe(viewed),
    })


@router.get("/partials/chat/session/{session_id}")
async def chat_session_history(request: Request, session_id: str, agent: str = ""):
    viewed = agents.get_agent(agent)
    if viewed.is_mirror:
        return await _mirror_chat_history(request, viewed, session_id)
    # Taken before anything is read: a reply stored from here on may not show.
    seen_at = time.time()
    # Hermes can't continue a messaging platform's session, nor one its
    # gateway refused to resume, so show its history view-only and let the
    # next message start a new chat.
    source = await asyncio.to_thread(get_session_source, session_id)
    view_only = _is_view_only(session_id, source)
    # Leaving the page closes a turn's stream, not the turn, which may still be
    # waiting on an approval, with retries queued behind it. Show them live
    # after the history, in the order they run: each stream replays its turn
    # from the start, so the rows Hermes already stored for the running one
    # are left out of the history.
    live_job = None if view_only else running_session_job(session_id)
    # Or a turn Hermes started itself, shown live the same way (B13). Only
    # one of them runs: a turn sent from here takes an owner turn's session.
    owner_job = None if view_only or live_job else running_owner_job(session_id)
    # The chat's queue: its own, or (opened by its compression tip) that of
    # the turn running under its root.
    queued_jobs = [] if view_only else queued_session_jobs(chat_queue_key(session_id))
    # The turns sent from here that are over are in the history.
    finished_jobs = [] if view_only else finished_session_jobs(session_id)
    # A turn's timer counts how long it has run: a Retry queued behind the
    # running turn starts when it leaves the queue (started_at), like chat.js
    # counts it live.
    live_turns = [
        {
            "job_id": job["job_id"],
            "text": chat_bubble_text(job["visible_text"]),
            "elapsed_ms": round(max(0.0, time.time() - job["started_at"]) * 1000)
            if job.get("started_at") else 0,
            "command_turn": bool(job.get("plain_text")),
        }
        for job in ([live_job] if live_job else []) + queued_jobs
    ]
    if owner_job is not None:
        live_turns.append(_owner_turn_context(owner_job))
        live_job = owner_job
    try:
        messages = await asyncio.to_thread(
            get_session_messages,
            session_id,
            # From when Hermes got the turn's prompt, not job["started_at"]: the
            # session's earlier prompt can finish (and store its reply) while this
            # turn waits for it, and that reply was cut from the history.
            before=live_job.get("history_from", live_job.get("started_at")) if live_job else None,
        )
    except StateDbUnavailable:
        # Hermes has stored no session yet (a fresh install has no state.db):
        # no history, as get_session_source found no session. Uncaught, the
        # chat remembered for coming back answered 500, not the 404 below.
        messages = []
    if source is None and not messages and not (live_job or queued_jobs or finished_jobs):
        # Neither Hermes nor this dashboard knows the session: it was deleted,
        # or it is the chat remembered for coming back (chat.js) and is gone.
        # Shown, it would be a blank chat whose next send Hermes refuses. A
        # new chat's session counts as soon as its run has it, before Hermes
        # stores any of it.
        return Response(status_code=404)
    # Its replies are marked seen by chat.js once this is on screen, not here:
    # a load the chat drops (a session picked since) never shows them.
    _name_finished_turns(messages, finished_jobs)
    return templates.TemplateResponse(request, "partials/chat_messages.html", {
        "messages": messages,
        "session_id": "" if view_only else session_id,
        "view_only_source": (await asyncio.to_thread(get_session_label, session_id, source)) if view_only else "",
        "viewed_session_id": session_id,
        "seen_at": seen_at,
        "live_turns": live_turns,
        # Turns Hermes started itself that are over: the history above has
        # them, so chat.js doesn't add them again (pollSessionStates).
        "shown_owner_jobs": [] if view_only else [job["job_id"] for job in ended_owner_jobs(session_id)],
    })


def _owner_turn_context(job: dict) -> dict:
    """How a turn Hermes started itself renders (partials/chat_send.html)."""
    return {
        "job_id": job["job_id"],
        "text": "",
        "owner_turn": True,
        "elapsed_ms": round(max(0.0, time.time() - job["started_at"]) * 1000),
    }


@router.get("/partials/chat/owner-turn/{job_id}")
async def chat_owner_turn(request: Request, job_id: str):
    """A turn Hermes started itself (B13), for the chat open on its session:
    chat.js adds it there, and its stream replays it from its start."""
    job = get_job(job_id)
    if job is None or not job.get("owner_turn"):
        return Response(status_code=404)
    context = _owner_turn_context(job)
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": "",
        "job_id": context["job_id"],
        "owner_turn": True,
        "elapsed_ms": 0 if job.get("done") else context["elapsed_ms"],
    })
