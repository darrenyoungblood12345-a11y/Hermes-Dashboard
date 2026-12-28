"""Cron jobs (scheduled) and running-task detection.

`hermes cron list` has no --json flag (verified), so this parses its
indented key-value text format:

    <job_id> [active|paused]
      Name:      ...
      Schedule:  ...
      Next run:  ISO timestamp
      Last run:  ISO timestamp  ok|<status>: <error>|...
      ⚠ The result was not delivered: ...

A last run's error is printed raw, so one that spans lines goes on below
its `Last run:` row, unindented: a no-agent script's is "Script exited with
code 1" and then its `stderr:` / `stdout:` (cron/scheduler_script.py), the
part that says what went wrong.

The state isn't only active/paused: Hermes lists a `[completed]` job whose
next run is `None`. Hermes v0.22 prints `Overdue:   <stamp>  (1h 10m ago — the
job has not fired; …)` in place of `Next run:` once an active job's next run
is 15 min past (hermes_cli/cron.py _next_run_row), and words the last run and
the `⚠` lines below it as _last_run_display and _job_warnings do. Older builds
printed `error: …` and `⚠ Delivery failed: …`.

A job is "running" while its agent session is open in state.db: the
scheduler creates a session with source 'cron' and sets ended_at when the run
finishes. (`~/.hermes/cron/.tick.lock` is no signal: the ticker keeps that
file and re-touches it every minute.) Before the gateway ran cron, the
session was `cron_<job_id>_<YYYYMMDD_HHMMSS>`; since, it is `local-<sha256>`,
and only its admission names the job (cron_run_sql).
"""
import json
import logging
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime

from app.agent_context import Agent, current_agent
from app.cache import swr_cache
from app.config import HERMES_HOME
from app.db import StateDbUnavailable, delegated_session_sql, query_state_db, state_db_columns
from app.hermes_cli import run_hermes

logger = logging.getLogger(__name__)

# Hermes's own store of the jobs `cron list` prints (its cron/jobs.py). Opened
# only for a list that has an id twice, to tell which row is the job's, and for
# a job that has the repo scan's name and doesn't show its skill, for its prompt
# (repo_scan._does_scan).
CRON_JOBS_PATH = HERMES_HOME / "cron" / "jobs.json"

JOB_HEADER_RE = re.compile(r"^\s{0,4}([0-9a-f]{8,16})\s+\[([\w-]+)\]\s*$")
JOB_NAME_RE = re.compile(r"^\s+Name:")
# A row of a job. One with nothing after its label, as a script that prints a
# list of its own can leave a job that never ran, says nothing and is no row.
FIELD_RE = re.compile(r"^\s+([A-Za-z ]+):\s+(\S.*)$")
# The rows Hermes prints under a job below its `Last run:` (hermes_cli/cron.py
# _job_rows, each `    {label + ':':<11}{value}`, and _job_warnings): a
# multi-line last-run error goes on until one of these, a job, or the blank
# line after the job. Not the rows above it (`Name:`, `Schedule:`, …): a line
# like those is the script's own output, and the reason it failed may follow.
JOB_ROW_RE = re.compile(r"^ {4}(?:(?:Dispatch|Execution):\s|⚠ |Delivery still in progress)")
# What `cron list` may print after the last job (_warn_if_gateway_not_running).
LIST_FOOTER_RE = re.compile(r"^ {2}⚠ +Scheduler is not ready")
# Hermes adds this to a failed last run, after its error (_last_run_display).
FAILURE_STREAK_RE = re.compile(r"\s+\(\d+ failures in a row\)$")
# A job that isn't scheduled to run (the user paused it, or it is disabled):
# its last run's failure is history, not something to see to now.
UNSCHEDULED_STATES = {"paused", "disabled"}
# A multi-line error's lines the card shows: its end, where a traceback says
# what went wrong, each cut to OUTPUT_LINE_MAX characters.
OUTPUT_LINES_SHOWN = 6
OUTPUT_LINE_MAX = 300
CRON_SESSION_ID_RE = re.compile(r"^cron_([0-9a-f]{8,16})_\d{8}_\d{6}$")
# Hermes's scheduler admits each gateway-era run into its `local-<sha256>`
# session as this principal, under request id `cron:<job id>:<execution id>`
# (hermes_state_keys.py). The session id is a hash of that request, so its
# admission row is the way back to the job, as for Hermes's own
# cron_run_identity (hermes_state_portability.py).
CRON_PRINCIPAL_ID = "cron-owner"
CRON_REQUEST_PREFIX = "cron:"
# A session's creation receipt, in state_meta under this prefix + its id.
LOCAL_POLICY_PREFIX = "gateway.local_policy.v1:"
# An open session older than this is an orphan (the gateway died mid-run and
# never ended it), not a live run. Real runs take minutes.
RUNNING_STALE_AFTER_S = 2 * 3600
# The runs recent_cron_runs answers with, at most.
RECENT_RUNS_MAX = 200
# `hermes cron list` takes ~1.7 s on a small server and the card polls every 20 s:
# serve the cached list at once, however long Home sat unused, and refresh it
# in the background. Only once refreshes fail does a list older than
# CRON_LIST_MAX_STALE_S give way to the CLI's error. A list that old says
# nothing about the runs any more: the card shows it without them until the
# refreshed list is in (load_cron_jobs).
CRON_LIST_FRESH_S = 10
CRON_LIST_MAX_STALE_S = 120
# What the CLI prints for "no time", e.g. the next run of a completed job.
NO_TIME_VALUES = {"", "none", "-", "—", "never", "n/a"}
# Last runs that need nothing from you, in Hermes's words (_last_run_display):
# it went fine, or it did and its result is still on its way. Every other
# status is a failure: "error: …", "blocked_config: skill … is not ready",
# "ran, but the result was not delivered (…)", ...
LAST_RUN_FINE = {"ok", "finished; delivery is still in progress"}
# The `⚠` lines that need you now. Not "⚠ Last failure at … — recovered
# since": Hermes keeps it for weeks after the job healed (while the failure
# is current, the last run's status says so already).
ATTENTION_WARNINGS = (
    "⚠ The result was not delivered",
    "⚠ Delivery UNVERIFIED",
    "⚠ missed scheduled fire",
)
# The card's label for a status is this long at most (status_label), the rest
# under it (status_rest).
STATUS_LABEL_MAX = 64
EVERY_RE = re.compile(r"^every\s+(\d+)\s*([smhd])", re.IGNORECASE)
STEP_RE = re.compile(r"^\*/(\d+)$")
UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# An active job is overdue once its last run is older than two of its
# intervals plus this grace, with no future run lined up.
OVERDUE_GRACE_S = 10 * 60
# The last cron action's outcome stays on the card this long, so an error
# isn't wiped by the next poll.
ACTION_NOTE_TTL_S = 5 * 60

_last_action: dict | None = None
_last_action_lock = threading.Lock()


# Why an action on an ambiguous job (parse_cron_list) is refused.
AMBIGUOUS_JOB = "that id is listed more than once, so it isn't clear which job it is"


def _time_value(value: str) -> str:
    return "" if value.strip().lower() in NO_TIME_VALUES else value


def _job_header(lines: list[str], index: int) -> re.Match | None:
    """The header of a job at lines[index], where Hermes prints the job's
    `Name:` row right below it. Without that row it is a line of a script's
    output, e.g. a container's id and state ("3f2a9c1b7d4e [running]")."""
    below = lines[index + 1] if index + 1 < len(lines) else ""
    return JOB_HEADER_RE.match(lines[index]) if JOB_NAME_RE.match(below) else None


def _ends_error(lines: list[str], index: int) -> bool:
    """Whether lines[index] ends a multi-line last-run error: a row of the
    job, the next job, or a blank line with nothing of the error after it
    (the blank line Hermes prints after each job). A blank line within the
    error, e.g. in a script's output, keeps it going."""
    line = lines[index]
    if _job_header(lines, index) or JOB_ROW_RE.match(line):
        return True
    if line.strip():
        return False
    rest = next((later for later in range(index + 1, len(lines)) if lines[later].strip()), None)
    return rest is None or bool(_job_header(lines, rest) or JOB_ROW_RE.match(lines[rest])
                                or LIST_FOOTER_RE.match(lines[rest]))


@swr_cache(CRON_LIST_FRESH_S, CRON_LIST_MAX_STALE_S)
def get_cron_jobs() -> list[dict]:
    # --all includes paused jobs (hidden by default), header shows [paused]
    return _own_rows(parse_cron_list(run_hermes("cron", "list", "--all", timeout=15), time.time()))


def stored_jobs() -> dict[str, dict]:
    """The jobs in Hermes's own store, by id and in its order; {} when it
    can't be read as one. An id it has twice comes without a job: nothing
    tells which of the two an action would reach."""
    try:
        stored = json.loads(CRON_JOBS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    jobs = stored.get("jobs") if isinstance(stored, dict) else stored
    by_id: dict[str, dict] = {}
    for job in jobs if isinstance(jobs, list) else []:
        if isinstance(job, dict) and isinstance(job.get("id"), str):
            by_id[job["id"]] = {} if job["id"] in by_id else job
    return by_id


def _own_rows(jobs: list[dict]) -> list[dict]:
    """The jobs of a list that has an id twice, each once: Hermes's own store
    tells them from the older listing a failed script's output can hold
    (parse_cron_list). A job's own row has the name its id has in the store;
    of several that have it, the one most like the job as it is now
    (_likeness), with the skills the job has now (_own_skills). The other rows
    are that output's, and so are those of ids the store doesn't have.

    What the store doesn't settle stays as it was, ambiguous: an id it has
    twice itself, or under another name; and every one when it can't be read
    or has none of these jobs (the list of a sticky profile, another home's:
    the card would go empty)."""
    if not any(job["ambiguous"] for job in jobs):
        return jobs
    kept, settled = [], False
    for job_id, stored in stored_jobs().items():
        rows = [job for job in jobs if job["id"] == job_id]
        name = str(stored.get("name") or "").strip()
        named = [job for job in rows if name and job["name"] == name]
        if named:
            own = max(named, key=lambda job: _likeness(job, stored))
            skills = _own_skills(own, named, stored)
            rows, settled = [{**own, "skills": skills, "ambiguous": False}], True
        kept += rows
    return kept if settled else jobs


def _own_skills(own: dict, named: list[dict], stored: dict) -> list[str]:
    """The skills of the job whose own row is taken to be `own`: what Hermes's
    store has for it, since an old listing's row can be alike in all else and
    have the skills of then (Scan now starts a job by its skills). From a
    store that keeps none, only those that every row as like the job has."""
    if "skills" in stored or "skill" in stored:
        skills = stored.get("skills") or [stored.get("skill")]
        return [skill for skill in skills if isinstance(skill, str)] if isinstance(skills, list) else []
    alike = [job for job in named if _likeness(job, stored) == _likeness(own, stored)]
    return [skill for skill in own["skills"] if all(skill in job["skills"] for job in alike)]


def _likeness(job: dict, stored: dict) -> tuple:
    """How like the job in Hermes's store a listed row is, to compare the rows
    of one job by: paused or not as it is (the one state both word alike),
    then its last run, its schedule and its next run."""
    return (
        (job["state"] == "paused") == (stored.get("state") == "paused"),
        _timestamp(job["last_run"]) or 0,
        job["schedule"] == stored.get("schedule_display"),
        _timestamp(job["next_run"]) or 0,
        # Alike so far: what Hermes flags came with time (the scheduler stopped).
        job["hermes_overdue"],
        job["needs_attention"],
    )


def parse_cron_list(output: str, listed_at: float) -> list[dict]:
    """The jobs `hermes cron list --all` printed (*output*), listed at
    *listed_at*: the local agent's CLI just now, or a mirror agent's at its
    last sync."""
    jobs = []
    current = None
    ran = False  # the current job's `Last run:` row has been read
    error_lines = None  # a multi-line last-run error's lines, while they go on
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if error_lines is not None:
            if not _ends_error(lines, index):
                error_lines.append(line.rstrip())
                continue
            _end_error(current, error_lines)
            error_lines = None
        header = _job_header(lines, index)
        if header:
            current = {
                "id": header.group(1),
                "state": header.group(2),
                "name": "",
                "schedule": "",
                "skills": [],
                "next_run": "",
                "last_run": "",
                "last_status": "",
                # The lines a multi-line last-run error goes on with.
                "last_output": [],
                "needs_attention": False,
                # Hermes printed `Overdue:` for the next run (is_overdue).
                "hermes_overdue": False,
                "ambiguous": False,
                # The cache can serve the list long after the CLI made it.
                "listed_at": listed_at,
            }
            jobs.append(current)
            ran = False
            continue
        if current is None:
            continue
        if line.strip().startswith("⚠ Delivery failed"):  # an older Hermes's
            current["needs_attention"] = True
            current["last_status"] = "delivery failed"
            continue
        if line[:1].isspace() and line.strip().startswith(ATTENTION_WARNINGS):
            current["needs_attention"] = True
            continue
        field = FIELD_RE.match(line)
        # Hermes prints a job's name, schedule and times down to its last run:
        # a row like them further down is something its script printed.
        if not field or ran:
            continue
        key, value = field.group(1).strip().lower(), field.group(2).strip()
        if key == "name":
            current["name"] = value
        elif key == "schedule":
            current["schedule"] = value
        elif key == "skills":
            current["skills"] = [skill.strip() for skill in value.split(",")]
        elif key == "next run":
            current["next_run"] = _time_value(value)
        elif key == "overdue":
            # The stamp, then Hermes's "(1h 10m ago — the job has not fired; …)".
            current["next_run"] = _time_value(value.split(None, 1)[0])
            current["hermes_overdue"] = True
        elif key == "last run":
            ran = True
            parts = value.split(None, 1)
            current["last_run"] = _time_value(parts[0])
            status = parts[1].strip() if len(parts) > 1 else "ok"
            current["last_status"] = status
            if status not in LAST_RUN_FINE:
                current["needs_attention"] = True
                error_lines = []
    if error_lines is not None:
        _end_error(current, error_lines)
    for job in jobs:
        if job["state"] in UNSCHEDULED_STATES:
            job["needs_attention"] = False
    # A failed script's output can hold a job listing of its own, which reads
    # as jobs here. Of an id that is listed twice, nothing here tells which
    # row is the job: none of them can be acted on, unless Hermes's own store
    # settles it (_own_rows).
    listed = Counter(job["id"] for job in jobs)
    for job in jobs:
        job["ambiguous"] = listed[job["id"]] > 1
    return jobs


def _end_error(job: dict, lines: list[str]) -> None:
    """A multi-line last-run error's lines below its first, without the
    blank lines around them. The failure streak Hermes adds at the very end
    goes back on the status line."""
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and (streak := FAILURE_STREAK_RE.search(lines[-1])):
        job["last_status"] += streak.group(0)
        lines[-1] = lines[-1][:streak.start()]
    job["last_output"] = lines


def status_label(status: str) -> str:
    """A last-run status short enough for the card: its first sentence (not
    the fix Hermes suggests after it), cut at a word boundary, and never
    inside a parenthesis ("ran, but the result was not delivered (D" read as
    nothing)."""
    text = " ".join(status.split())
    depth = 0
    for index, char in enumerate(text):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "." and depth <= 0 and text[index + 1:index + 2] == " ":
            text = text[:index]
            break
    if len(text) <= STATUS_LABEL_MAX:
        return text
    cut = text[:STATUS_LABEL_MAX]
    if text[STATUS_LABEL_MAX] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    if cut.count("(") > cut.count(")"):
        cut = cut[:cut.rindex("(")] or cut
    return cut.rstrip(" ,.;:—–-(") + "…"


def status_rest(status: str, label: str) -> str:
    """What a status's label (status_label) leaves out: the fix Hermes
    suggests after its first sentence ("Check the target with `hermes cron
    status` ..."), or the end of a sentence cut short ("(2 failures in a
    row)"). The card shows it under the label: in a hover title it was out
    of reach on touch and from the keyboard."""
    text = " ".join(status.split())
    head = label.removesuffix("…")
    return text[len(head):].lstrip(" .") if text.startswith(head) else ""


def schedule_interval_s(schedule: str) -> int | None:
    """The longest gap a schedule allows between runs, roughly: "every 5m"
    is 300; a cron expression gets the period of its coarsest fixed field
    (weekly for a day of the week, daily for an hour, ...). None when the
    schedule isn't recognised."""
    every = EVERY_RE.match(schedule.strip())
    if every:
        return int(every.group(1)) * UNIT_S[every.group(2).lower()]
    fields = schedule.split()
    if len(fields) != 5:
        return None
    minute, hour, day, month, weekday = fields
    if month != "*":
        return 366 * 86400
    if day != "*":
        return 31 * 86400
    if weekday != "*":
        return 7 * 86400
    if hour != "*":
        step = STEP_RE.match(hour)
        return int(step.group(1)) * 3600 if step else 86400
    if minute != "*":
        step = STEP_RE.match(minute)
        return int(step.group(1)) * 60 if step else 3600
    return 60


def _timestamp(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def is_overdue(job: dict, now: float) -> bool:
    """An active job Hermes says is overdue, or whose last run is far older
    than its schedule allows.

    A future next run means the scheduler has the job lined up (e.g. one
    resumed after a long pause), so that isn't overdue. A job that never ran
    (a new one) is overdue once its first run is past the grace: the
    scheduler moves the next run on as it starts one."""
    if job["state"] != "active":
        return False
    if job.get("hermes_overdue"):
        return True
    next_run = _timestamp(job["next_run"])
    if next_run is not None and next_run > now:
        return False
    last_run = _timestamp(job["last_run"])
    if last_run is None:
        return next_run is not None and now - next_run > OVERDUE_GRACE_S
    interval = schedule_interval_s(job["schedule"])
    if interval is None:
        return False
    return now - last_run > 2 * interval + OVERDUE_GRACE_S


def load_cron_jobs() -> tuple[list[dict], str | None]:
    """Jobs for the Tasks card, or ([], message) when the hermes CLI fails —
    the card then shows the error instead of the whole section 500ing.

    A list older than CRON_LIST_MAX_STALE_S (Home sat unused, so the cache
    serves the old list while it refreshes in the background) is `outdated`:
    by now its next runs are past and its last runs not the last, so the card
    leaves them out and flags nothing overdue until the refreshed list is in.
    A job without a listing time counts as listed now."""
    agent = current_agent()
    if agent.is_mirror:
        return mirror_cron_jobs(agent), None
    try:
        jobs = get_cron_jobs()
    except RuntimeError as e:
        return [], str(e)[:200]
    now = time.time()
    return [_job_as_of(job, now) for job in jobs], None


def mirror_cron_jobs(agent: Agent) -> list[dict]:
    """A mirror agent's jobs, from what its own `hermes cron list --all`
    printed at the last sync (the copy's cron_list.txt): none when nothing
    was copied. To look at: `read_only`, so the card gives them no buttons.

    They are as of when that list was made, however long ago (a later sync
    may have kept it): never "outdated" (which would have the card ask again
    every 2 s for a list only a sync brings), and overdue only if they were
    when the list was made, not for the time a sleeping laptop has been away
    since."""
    from app.services import agent_sync

    try:
        output = (agent.home / "cron_list.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    status = agent_sync.sync_status(agent)
    listed_at = status.get("cron_listed_at") or status.get("collected_at") or status.get("synced_at") or time.time()
    jobs = []
    for job in parse_cron_list(output, listed_at):
        shown = _job_as_of(job, listed_at)
        jobs.append({**shown, "outdated": False, "read_only": True, "agent_tag": agent.tag})
    return jobs


def output_shown(lines: list[str]) -> list[str]:
    """The lines of a multi-line error the card shows (OUTPUT_LINES_SHOWN of
    its end, "…" for the ones before), each cut to OUTPUT_LINE_MAX."""
    shown = ["…"] if len(lines) > OUTPUT_LINES_SHOWN else []
    for line in lines[-OUTPUT_LINES_SHOWN:]:
        shown.append(line if len(line) <= OUTPUT_LINE_MAX else line[:OUTPUT_LINE_MAX - 1] + "…")
    return shown


def load_current_cron_jobs() -> tuple[list[dict], str | None]:
    """load_cron_jobs from a list the CLI makes now (~2 s on a small server): for
    a reader that can't make do with an outdated one. The list it makes is
    the cached one from then on."""
    get_cron_jobs.cache_clear()
    return load_cron_jobs()


def _job_as_of(job: dict, now: float) -> dict:
    status = job.get("last_status") or ""
    label = status_label(status)
    job = {**job, "status_label": label, "status_rest": status_rest(status, label),
           "output_shown": output_shown(job.get("last_output") or [])}
    if now - job.get("listed_at", now) > CRON_LIST_MAX_STALE_S:
        return {**job, "outdated": True, "overdue": False}
    return {**job, "outdated": False, "overdue": is_overdue(job, now)}


class CronAttempt:
    """One press of an action whose outcome can come in twice: a run's
    "Started a run of", and its failure once it was left running."""

    def __init__(self) -> None:
        self.recorded = False
        self.failed_late = False


def record_cron_action(
    message: str, ok: bool, job_id: str = "", action: str = "",
    attempt: CronAttempt | None = None, late_failure: bool = False,
) -> None:
    """Remember an action's outcome for the card's note. The job and action
    let the card tell when the note stands in for a removed job's button.
    An attempt's `late_failure` replaces that attempt's own note, never a
    newer action's; the attempt's first outcome, recorded after it, is
    dropped."""
    global _last_action
    with _last_action_lock:
        if attempt is not None:
            if late_failure:
                if attempt.recorded and (_last_action is None or _last_action["attempt"] is not attempt):
                    return
                attempt.failed_late = True
            elif attempt.failed_late:
                return
            attempt.recorded = True
        _last_action = {"message": message, "ok": ok, "job_id": job_id, "action": action, "at": time.time(),
                        "attempt": attempt}


def recent_cron_action() -> dict | None:
    """The last cron action's outcome while it is under ACTION_NOTE_TTL_S
    old, with its age, or None."""
    note = _last_action
    if note is None:
        return None
    age = time.time() - note["at"]
    if age > ACTION_NOTE_TTL_S:
        return None
    return {**note, "age_s": int(age)}


def cron_run_sql(alias: str = "sessions") -> str:
    """Select-list columns cron_request_id and cron_policy_job, the admission
    cron_run_job reads a cron session's job from: NULL for other sessions,
    and on a state.db from before session_admissions."""
    if not {"seq", "request_id", "principal_id", "target_session_id"} <= state_db_columns("session_admissions"):
        return "NULL AS cron_request_id, NULL AS cron_policy_job"
    request = (
        f"(SELECT request_id FROM session_admissions WHERE principal_id = '{CRON_PRINCIPAL_ID}'"
        f" AND target_session_id = {alias}.id ORDER BY seq LIMIT 1)"
    )
    # The job the creation receipt's policy names, for a request id with more
    # than one ":" (Hermes's _CRON_POLICY_JOB_SQL). json_extract raises on
    # text that isn't JSON, hence json_valid first.
    policy = "NULL"
    if {"key", "value"} <= state_db_columns("state_meta"):
        policy = (
            "(SELECT CASE WHEN json_valid(r) THEN json_extract(r, '$.cron_job.id') END FROM"
            " (SELECT CASE WHEN json_valid(value) THEN json_extract(value, '$.policy.request_json') END AS r"
            f" FROM state_meta WHERE key = '{LOCAL_POLICY_PREFIX}' || {alias}.id))"
        )
    return (
        f"CASE WHEN {alias}.source = 'cron' THEN {request} END AS cron_request_id, "
        f"CASE WHEN {alias}.source = 'cron' THEN {policy} END AS cron_policy_job"
    )


def cron_run_job(request_id: str | None, policy_job: str | None = None) -> str:
    """The job id in a cron run's admission request id, or "" (Hermes's
    cron_run_from_request). An execution id never holds ":", so one ":"
    after the prefix splits job from execution; with more, only the job the
    run's creation receipt names (`policy_job`) can claim it."""
    if not isinstance(request_id, str) or not request_id.startswith(CRON_REQUEST_PREFIX):
        return ""
    rest = request_id[len(CRON_REQUEST_PREFIX):]
    if rest.count(":") == 1:
        job_id, _, execution_id = rest.partition(":")
        if job_id and execution_id:
            return job_id
    if isinstance(policy_job, str) and policy_job and rest.startswith(f"{policy_job}:") \
            and len(rest) > len(policy_job) + 1:
        return policy_job
    return ""


def mirror_tasks_card_context(agent: Agent) -> dict:
    """The Tasks card of a mirror agent's own page: its jobs as of the last
    sync, to look at. No Running section: a run in progress when the copy
    was made says nothing about now."""
    return {
        "jobs": mirror_cron_jobs(agent), "jobs_error": None, "refreshing": False,
        "running": [], "running_error": None, "last_action": None, "mirror_card": agent.label,
    }


def tasks_card_context() -> dict:
    """What partials/tasks.html renders, for the poll and the cron actions.
    With mirror agents set up (app/agents.py) their jobs follow the local
    agent's, each row tagged with its agent; what runs, and what is being
    refreshed, stays the local agent's."""
    from app import agents

    jobs, jobs_error = load_cron_jobs()
    running, running_error = load_running_tasks()
    mirrors = agents.mirror_agents()
    if mirrors:
        tag = agents.local_agent().tag
        # New rows: the listed ones are the cache's own.
        jobs = [{**job, "agent_tag": tag} for job in jobs]
        running = [{**task, "agent_tag": tag} for task in running]
        for agent in mirrors:
            jobs += mirror_cron_jobs(agent)
    return {
        "jobs": jobs,
        "jobs_error": jobs_error,
        # An outdated list is being refreshed: the card asks again shortly.
        # (A mirror's rows are never outdated: mirror_cron_jobs.)
        "refreshing": any(job["outdated"] for job in jobs),
        "running": running,
        "running_error": running_error,
        "last_action": recent_cron_action(),
    }


def load_running_tasks() -> tuple[list[dict], str | None]:
    """Running tasks for the Tasks card, or ([], message) when state.db exists
    but can't be read: no permission (on the file or a directory above it), a
    corrupt file, or a lock that outlasts query_state_db's retries. The cron
    table comes from the CLI, so it still renders with its buttons; only the
    Running section shows the error."""
    try:
        return get_running_tasks(), None
    except sqlite3.Error as e:
        logger.warning("Couldn't read running cron sessions from state.db: %s: %s", type(e).__name__, e)
        return [], str(e)[:200]


def get_running_tasks() -> list[dict]:
    """Cron runs in progress, newest first, named after their job.

    No-agent script jobs open no session, so they never show here. A
    subagent of a run keeps the run's 'cron' source, but is part of that run,
    not one of its own. Not
    cached: one small query, and the elapsed time must be current. A missing
    state.db means nothing is running; one that can't be read raises
    sqlite3.Error (load_running_tasks turns that into a card note).
    """
    now = time.time()
    try:
        rows = query_state_db(
            f"""
            SELECT id, started_at, {_active_at_sql()} AS active_at, {cron_run_sql()} FROM sessions
            WHERE source = 'cron' AND ended_at IS NULL AND started_at >= ?
              AND NOT {delegated_session_sql()}
            ORDER BY started_at DESC
            """,
            (now - RUNNING_STALE_AFTER_S,),
        )
    except StateDbUnavailable:
        return []
    if not rows:
        return []
    names = {job["id"]: job["name"] for job in load_cron_jobs()[0]}
    running = []
    for row in rows:
        match = CRON_SESSION_ID_RE.match(row["id"])
        job_id = match.group(1) if match else cron_run_job(row["cron_request_id"], row["cron_policy_job"])
        running.append({
            "id": row["id"],
            "job_id": job_id,
            "name": names.get(job_id) or (f"Cron job {job_id}" if job_id else "Cron job"),
            "elapsed_s": max(0, int(now - row["started_at"])),
            # How long since the run last showed itself, None when state.db
            # keeps no sign of that (_active_at_sql).
            "idle_s": None if row["active_at"] is None else max(0, int(now - row["active_at"])),
            "status": "running",
        })
    return running


def _active_at_sql(alias: str = "sessions") -> str:
    """An expression for when a session last showed itself: the later of its
    last_activity_at and its last message, NULL on a state.db that keeps
    neither. A run that has shown nothing for longer than Hermes lets a cron
    run sit idle (HERMES_CRON_TIMEOUT, 10 minutes) is one that died with its
    session left open."""
    parts = []
    if "last_activity_at" in state_db_columns("sessions"):
        parts.append(f"SELECT {alias}.last_activity_at AS v")
    if {"session_id", "timestamp"} <= state_db_columns("messages"):
        parts.append(f"SELECT MAX(m.timestamp) AS v FROM messages AS m WHERE m.session_id = {alias}.id")
    if not parts:
        return "NULL"
    return f"(SELECT MAX(v) FROM ({' UNION ALL '.join(parts)}))"


def _runs_of_sql(job_ids: list[str]) -> tuple[str, list[str]]:
    """A WHERE condition for the cron sessions of these jobs, and its
    parameters: by the session's id, or by the admission cron_run_job reads
    (cron_run_sql). It may let one through that is another job's by that."""
    tests = ["id GLOB ?"] * len(job_ids)
    params = [f"cron_{job_id}_*" for job_id in job_ids]
    if {"request_id", "principal_id", "target_session_id"} <= state_db_columns("session_admissions"):
        requests = " OR ".join(["request_id GLOB ?"] * len(job_ids))
        tests.append(f"id IN (SELECT target_session_id FROM session_admissions"
                     f" WHERE principal_id = '{CRON_PRINCIPAL_ID}' AND ({requests}))")
        params += [f"{CRON_REQUEST_PREFIX}{job_id}:*" for job_id in job_ids]
    return f"({' OR '.join(tests)})", params


def recent_cron_runs(since: float, job_ids: list[str]) -> list[dict]:
    """The runs of these cron jobs started at or after `since`, newest first,
    the ended ones too: each with its job's id, when it started and when it
    ended (None while its session is open). For a reader that asks how a job's
    last run went (services/repo_scan_outcome.py): the cron list only has when
    it ended. Only these jobs' runs are asked for: of all jobs', the newest
    RECENT_RUNS_MAX can be of the last few hours. A missing state.db means no
    runs; one that can't be read raises sqlite3.Error."""
    if not job_ids:
        return []
    try:
        of_jobs, params = _runs_of_sql(job_ids)
        rows = query_state_db(
            f"""
            SELECT id, started_at, ended_at, {cron_run_sql()} FROM sessions
            WHERE source = 'cron' AND started_at >= ? AND {of_jobs} AND NOT {delegated_session_sql()}
            ORDER BY started_at DESC LIMIT {RECENT_RUNS_MAX}
            """,
            (since, *params),
        )
    except StateDbUnavailable:
        return []
    runs = []
    for row in rows:
        match = CRON_SESSION_ID_RE.match(row["id"])
        job_id = match.group(1) if match else cron_run_job(row["cron_request_id"], row["cron_policy_job"])
        if job_id in job_ids:
            runs.append({"id": row["id"], "job_id": job_id,
                         "started_at": row["started_at"], "ended_at": row["ended_at"]})
    return runs


def load_recent_cron_runs(since: float, job_ids: list[str]) -> tuple[list[dict], str | None]:
    """recent_cron_runs, or ([], message) when state.db can't be read."""
    try:
        return recent_cron_runs(since, job_ids), None
    except sqlite3.Error as e:
        logger.warning("Couldn't read cron runs from state.db: %s: %s", type(e).__name__, e)
        return [], str(e)[:200]
