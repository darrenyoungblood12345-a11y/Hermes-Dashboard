"""The Tasks card's actions on a cron job: pause, resume, run, remove. Each
answers with the refreshed card, so the HTMX swap shows the new state."""
import re

from fastapi import APIRouter, Request

from app.deps import templates
from app.hermes_cli import HermesCommandFailed, run_hermes, start_hermes
from app.services.tasks import get_cron_jobs, load_cron_jobs, record_cron_action, tasks_card_context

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
    if action not in CRON_ACTIONS:
        message, ok = f"Unknown action: {action[:40]}", False
        record_cron_action(message, ok=ok)
        return message, ok
    if not JOB_ID_RE.match(job_id):
        message, ok = f"Invalid job id: {job_id[:40]}", False
        record_cron_action(message, ok=ok)
        return message, ok
    # Looked up first: a removed job is gone from the refreshed list.
    name = next((job["name"] for job in load_cron_jobs()[0] if job["id"] == job_id), "") or job_id
    try:
        if action == "run":
            # `hermes cron run` runs the whole job before it exits (a repo
            # scan, ~14 min): it runs on in the background, and the card's
            # Running and Last run show how it goes.
            try:
                output = start_hermes("cron", "run", job_id, wait_s=CRON_RUN_FAIL_FAST_S)
            except HermesCommandFailed as failed:
                # A run that ran and failed exits 1 (hermes_cli/cron.py
                # _job_action), and its verdict says so: "Ran now: failed.",
                # not "Couldn't run" and the CLI's whole output.
                if not _cron_run_verdict(failed.output).startswith("Ran now:"):
                    raise
                output = failed.output
            message, ok = _cron_run_outcome(name, output)
        else:
            run_hermes("cron", action, job_id, timeout=60)
            message, ok = f"{CRON_ACTIONS[action]} '{name}'", True
    except Exception as e:
        message, ok = f"Couldn't {action} '{name}': {str(e)[:200]}", False
    record_cron_action(message, ok=ok, job_id=job_id, action=action)
    # The card (and the next /cron) lists the job as it is now.
    get_cron_jobs.cache_clear()
    return message, ok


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
