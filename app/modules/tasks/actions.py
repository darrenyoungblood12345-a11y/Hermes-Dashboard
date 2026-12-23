"""The Tasks card's actions on a cron job: pause, resume, run, remove. Each
answers with the refreshed card, so the HTMX swap shows the new state."""
import re
from typing import Callable

from fastapi import APIRouter, Request

from app.deps import templates
from app.hermes_cli import HermesCommandFailed, output_tail, run_hermes, start_hermes
from app.services.tasks import (
    AMBIGUOUS_JOB,
    CronAttempt,
    get_cron_jobs,
    load_cron_jobs,
    record_cron_action,
    tasks_card_context,
)

router = APIRouter(prefix="/actions")

# Success notes, by action: "<verb> '<job name>'".
CRON_ACTIONS = {"pause": "Paused", "resume": "Resumed", "run": "Started a run of", "remove": "Removed"}
JOB_ID_RE = re.compile(r"^[0-9a-f]{8,16}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# How long a started run gets to fail (an unknown job, a run Hermes refuses)
# before the card says it started: the CLI itself takes ~2 s to start on a small server.
CRON_RUN_FAIL_FAST_S = 5


def _render_tasks(request: Request):
    get_cron_jobs.cache_clear()
    # Only the action's own response announces its note; the polls keep it quiet.
    return templates.TemplateResponse(request, "partials/tasks.html", {**tasks_card_context(), "announce": True})


@router.post("/cron/{job_id}/{action}")
def cron_action(request: Request, job_id: str, action: str):
    perform_cron_action(job_id, action)
    return _render_tasks(request)


def perform_cron_action(job_id: str, action: str) -> tuple[str, bool]:
    """Pause, resume, run or remove cron job *job_id* as the Tasks card's
    buttons do (and web chat's /cron, slash_commands.py): its note and
    whether it went as asked. The outcome is remembered (record_cron_action),
    so the card's next polls keep showing it instead of wiping it 20 s later.
    Blocks on the Hermes CLI: call it from a worker thread or a sync route."""
    message, ok, _under_way = _perform_cron_action(job_id, action)
    return message, ok


def run_cron_job(
    job_id: str, on_exit: Callable[[str | None, bool], None] | None = None,
) -> tuple[str, bool, bool | None]:
    """perform_cron_action's "run" for a caller that follows the run (the
    Repos tab's "Scan now", services/repo_scan.py): its note, whether it went
    as asked, and whether the run is under way. True: the CLI was left
    running it, and `on_exit(error, queued)` is called when that ends, after
    the card's note tells a failure: with None or what went wrong, and
    whether the run is still Hermes's to make (_late_run_end). None: Hermes
    took it on itself (in the background, or for its scheduler's next tick),
    so only state.db shows how it goes. False: it didn't start, or it ran and
    is over."""
    return _perform_cron_action(job_id, "run", on_exit)


def _late_run_failure(name: str, error: str) -> tuple[str, bool]:
    """The card's note for a run that was left running and then failed
    (*error*, start_hermes's), worded as one that fails at once is."""
    verdict = _cron_run_verdict(error)
    if not verdict.startswith("Ran now:"):
        # A one-line output follows "hermes cron run <id> failed (exit 1): ".
        verdict = verdict.partition("): ")[2]
    if verdict.startswith("Ran now:"):
        return _cron_run_outcome(name, verdict)
    return f"Couldn't run '{name}': {output_tail(error, 200)}", False


def _late_run_end(name: str, output: str) -> tuple[str | None, bool]:
    """How a run that was left running ended, by the last line its CLI printed
    as it exited without an error: what went wrong (None: nothing), and
    whether Hermes has the run in its own hands, so that it is yet to end:
    waiting for the scheduler's next tick, in the background, or begun by the
    scheduler before this one could be (which the first says then). A last
    line that is no verdict known here tells neither: the run is over."""
    verdict = _cron_run_verdict(output)
    message, ok = _cron_run_outcome(name, output)
    if verdict.startswith("Ran now:"):
        return (None if ok else message), False
    if verdict.startswith("Already being fired"):
        return message, True
    return None, ok and bool(verdict)


def _perform_cron_action(job_id: str, action: str, on_exit=None) -> tuple[str, bool, bool | None]:
    under_way = False
    if action not in CRON_ACTIONS:
        message, ok = f"Unknown action: {action[:40]}", False
        record_cron_action(message, ok=ok)
        return message, ok, under_way
    if not JOB_ID_RE.match(job_id):
        message, ok = f"Invalid job id: {job_id[:40]}", False
        record_cron_action(message, ok=ok)
        return message, ok, under_way
    # Looked up first: a removed job is gone from the refreshed list.
    found = next((job for job in load_cron_jobs()[0] if job["id"] == job_id), {})
    if found.get("ambiguous"):
        message, ok = f"Couldn't {action} {job_id}: {AMBIGUOUS_JOB}. Nothing was changed.", False
        record_cron_action(message, ok=ok)
        return message, ok, under_way
    name = found.get("name") or job_id
    attempt = CronAttempt()
    printed: list[str] = []  # by a run left running that ended without an error

    def run_ended(error: str | None) -> None:
        # From the reaper thread, once a run left running has ended.
        queued = False
        if error is not None:
            message, ok = _late_run_failure(name, error)
        else:
            error, queued = _late_run_end(name, "".join(printed))
            message, ok = error, False
        if error is not None:
            get_cron_jobs.cache_clear()
            record_cron_action(message, ok=ok, job_id=job_id, action="run", attempt=attempt, late_failure=True)
        if on_exit is not None:
            on_exit(error, queued)

    try:
        if action == "run":
            # `hermes cron run` runs the whole job before it exits (a repo
            # scan, ~14 min): it runs on in the background, and the card's
            # Running and Last run show how it goes.
            try:
                output = start_hermes("cron", "run", job_id, wait_s=CRON_RUN_FAIL_FAST_S, on_exit=run_ended,
                                      on_output=printed.append)
            except HermesCommandFailed as failed:
                # A run that ran and failed exits 1 (hermes_cli/cron.py
                # _job_action), and its verdict says so: "Ran now: failed.",
                # not "Couldn't run" and the CLI's whole output.
                if not _cron_run_verdict(failed.output).startswith("Ran now:"):
                    raise
                output = failed.output
            message, ok = _cron_run_outcome(name, output)
            if output is None:
                under_way = True
            elif ok and not _cron_run_verdict(output).startswith("Ran now:"):
                under_way = None
        else:
            run_hermes("cron", action, job_id, timeout=60)
            message, ok = f"{CRON_ACTIONS[action]} '{name}'", True
    except Exception as e:
        message, ok = f"Couldn't {action} '{name}': {str(e)[:200]}", False
    record_cron_action(message, ok=ok, job_id=job_id, action=action, attempt=attempt)
    # The card (and the next /cron) lists the job as it is now.
    get_cron_jobs.cache_clear()
    return message, ok, under_way


def _cron_run_verdict(output: str | None) -> str:
    """The last line `hermes cron run` printed: its verdict on the run."""
    lines = [line.strip() for line in ANSI_RE.sub("", output or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _cron_run_outcome(name: str, output: str | None) -> tuple[str, bool]:
    """The card's note for a Run, and whether it went as asked. Left running
    (None), the run started. A CLI that finished at once ends with Hermes's
    verdict on the run (hermes_cli/cron.py _run_outcome): it ran, it went to
    the background, it waits for the next tick, or it was skipped. A skipped
    one, e.g. a second Run while the first still goes ("Already being fired
    by the scheduler; not run again."), used to read "Started a run of"."""
    verdict = _cron_run_verdict(output)
    started = f"{CRON_ACTIONS['run']} '{name}'"
    if output is None or not verdict or verdict.startswith("Running in background"):
        return started, True
    if verdict.startswith("Ran now:"):
        # succeeded, failed, or cancelled (v0.23 exits 0 for a cancelled run,
        # which read "Ran 'X': cancelled" as a success).
        outcome = verdict.split(":", 1)[1].strip().rstrip(".")
        if outcome == "cancelled":
            return f"The run of '{name}' was cancelled", False
        return f"Ran '{name}': {outcome}", outcome == "succeeded"
    if verdict.startswith("It will run on the next scheduler tick"):
        return f"'{name}' will run on the next scheduler tick", True
    if " job: " in verdict or verdict.startswith("Next run:"):
        return started, True  # no verdict line (an older Hermes)
    return f"Didn't run '{name}': {verdict[:200]}", False
