"""The chat jobs view on the Hermes page."""
import re
import time

from fastapi import APIRouter, Request

from app.deps import templates
from app.services.chat import (
    REFUSED_TURN_ERROR,
    STALLED_TURN_ERROR,
    get_diagnostics,
    get_job,
    get_jobs,
)
from app.services.projects import visible_chat_text

router = APIRouter(prefix="/partials")

JOBS_SHOWN = 20
JOB_TEXT_CHARS = 80
ACTIVE_JOB_STATES = ("running", "waiting")
# get_diagnostics() keeps whatever precedes the first ":" of an error as its
# category. Only an exception-type-like word is safe to show; anything else
# (a sentence, a path, a token) is collapsed to "Error".
SAFE_CATEGORY = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,59}")
# The dashboard's own turn failures are sentences with no "Type:" prefix, so
# get_diagnostics() files them all under "Error". Name the known ones; the
# last is the session-setup timeout message in chat._run_chat_turn_serialized.
FAILURE_LABELS = {
    REFUSED_TURN_ERROR: "Refused",
    STALLED_TURN_ERROR: "Stalled",
    "Hermes did not respond in time. Send the message again.": "Timed out",
}


def _age(created: float, now: float) -> str:
    seconds = max(0, int(now - created))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def _since(job: dict) -> float:
    """When a job card's age counts from: when the run ended, once it has (a
    turn has no total time limit, so its start says little about its end),
    else when it was sent."""
    return job["finished"] or job["created"]


def _short_session(session_id: str) -> str:
    return session_id[:8] if session_id else "new"


def _job_text(text: str) -> str:
    """First line of the prompt, truncated.

    get_jobs() caps the prompt at 200 characters, which can cut a hidden
    project-context wrapper before visible_chat_text() can strip it; keeping
    only the first line means the context body never reaches the page.
    """
    lines = visible_chat_text(text or "").strip().splitlines()
    line = lines[0].strip() if lines else ""
    if len(line) > JOB_TEXT_CHARS:
        return line[:JOB_TEXT_CHARS - 1].rstrip() + "…"
    return line


def _safe_category(category: str) -> str:
    category = (category or "").strip()
    return category if SAFE_CATEGORY.fullmatch(category) else "Error"


def _failure_label(failure: dict) -> str:
    # The raw error is only compared, never shown.
    error = (get_job(failure["job_id"]) or {}).get("error")
    return FAILURE_LABELS.get(error) or _safe_category(failure["category"])


@router.get("/chat/jobs")
async def chat_jobs(request: Request):
    # async on purpose: chat jobs are mutated on the event loop (sends add
    # them, and get_jobs() drops the expired ones), so reading them from the
    # threadpool could race a send ("dict changed size").
    now = time.monotonic()
    cards = sorted(
        get_jobs().values(),
        key=lambda job: (job["state"] not in ACTIVE_JOB_STATES, -_since(job)),
    )
    jobs = [
        {
            "state": job["state"] or "unknown",
            "session": _short_session(job["session_id"]),
            "text": _job_text(job["visible_text"]),
            "age": _age(_since(job), now),
            "error": job["error"],
        }
        for job in cards[:JOBS_SHOWN]
    ]
    diagnostics = get_diagnostics()
    failures = [
        {
            "category": _failure_label(failure),
            "session": _short_session(failure["session_id"]),
            "age": _age(failure["finished"], now),
        }
        for failure in diagnostics["recent_failures"]
    ]
    return templates.TemplateResponse(request, "partials/chat_jobs.html", {
        "jobs": jobs,
        "hidden_jobs": max(0, len(cards) - JOBS_SHOWN),
        "bridge_state": diagnostics["bridge_state"],
        "running": diagnostics["jobs_running"],
        "waiting": diagnostics["jobs_waiting"],
        "failed": diagnostics["jobs_failed"],
        "failures": failures,
    })
