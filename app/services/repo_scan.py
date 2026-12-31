"""The Repos tab's "Scan now": start Hermes's repo-bug-scan cron job right
away instead of waiting for 11:30 pm or 5 am (deploy/REPO_SCAN.md).

- It starts the job Hermes already has, as the Tasks card's "run" does
  (`hermes cron run <id>`): the dashboard still only reads the scan files.
- GitHub is asked afresh first. When no repo is new or changed, nothing is
  started: the run would only answer "No new or changed repos."
- One scan at a time. A scan is running while a run of a scan job is open in
  state.db (services/tasks.py), while Hermes's own lock says so
  (repo-scans/.scan-lock.json, which the procedure writes), and for
  START_GRACE_S after a start from here, until those two can show it. Two
  presses at once are told apart by a lock: the second is refused.

- A scan that is over without having said so doesn't count as running: its
  lock or its session left behind (_signs). The page says how the last scan
  ended when that wasn't well (services/repo_scan_outcome.py), and what a
  dead one left tells of it until a later scan has ended (_died_last). The next
  press releases the lock such a scan left, since Hermes's procedure would
  refuse to scan while it says "running". That file is the only thing here
  that writes into Hermes's scans.

What a press came to is kept as the page's note for NOTE_TTL_S, so a reload
still shows it.
"""
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from functools import partial

from app.hermes_cli import output_tail
from app.services import repo_scan_outcome, repos, tasks

logger = logging.getLogger(__name__)

# A scan job loads the skill REPO_SCAN.md's prompt has Hermes make
# (repos.SCAN_SKILL: `hermes cron list` prints a job's skills), or is named as
# that prompt names the two: "Repo bug scan (11:30 pm)", "Repo bug scan (5 am)".
# What stands in the brackets says when it runs, and nothing else.
SCAN_JOB_NAMES = ("repo bug scan", "repo-bug-scan")
SCAN_JOB_NAME_RE = re.compile(
    r"(?:repo bug scan|repo-bug-scan)"
    r"(?: \((?:[\d:. ]|am|pm|at|every|daily|nightly|night|morning|noon|evening|midnight)+\))?",
    re.IGNORECASE)
# The scan as a job's prompt names it ("Run the repo-bug-scan procedure now."),
# or the folder it writes to, in a prompt that has the procedure itself.
SCAN_IN_PROMPT_RE = re.compile(r"repo[- ]bug[- ]scan|repo-scans", re.IGNORECASE)
LOCK_NAME = repo_scan_outcome.LOCK_NAME
# The procedure's own rule: a lock older than this is a scan that died.
LOCK_STALE_AFTER_S = 3 * 3600
# A lock stamped later than now by more than this is another clock's, not a scan.
LOCK_AHEAD_S = 5 * 60
# From a start, or from Hermes's answer that it queued the run, until the run
# shows in state.db or in Hermes's lock: the CLI takes ~2 s to start, a run
# handed to the scheduler waits for its next tick (a minute), and the agent
# then has to open its session and write the lock.
START_GRACE_S = 3 * 60
NOTE_TTL_S = 5 * 60
# A failed run's error in the note is this long at most (its end).
ERROR_MAX = 300
# "Scan finished" is said only for a scan this process saw running within
# this long: the poll of a page comes every POLL_S, a hidden tab's less often.
SEEN_RUNNING_S = 10 * 60
# The poll of a page that shows a scan running.
POLL_S = 15
# A scan that has shown nothing for this long has died (its process was
# killed, the machine went down): Hermes itself ends a cron run that sits
# idle for 10 minutes (HERMES_CRON_TIMEOUT), and a scan writes its run's
# files into the scans folder as it goes. Three times that, since a scan that
# is taken for dead while it runs gets a second one started beside it.
DEAD_IDLE_S = 30 * 60
# A lock or a session that began from this long before a start made here is
# that start's (the clocks of the CLI and of the agent that writes the lock).
OWN_START_SLACK_S = 5

# One press at a time gets to look and start.
_start_lock = threading.Lock()
_state_lock = threading.Lock()
# The start made from here that may not show anywhere else yet.
_started: dict | None = None
_note: dict | None = None
# When a scan last showed itself (state.db, Hermes's lock, or its CLI ending
# without an error), until its end has been said.
_seen_running: float | None = None
# When the last start made from here failed: a scan that began before then and
# still shows as running (its lock, left behind) is that one, not one to call
# finished.
_failed_at: float | None = None
# The last start made from here whose CLI has ended, from `at` to `exit`: a
# lock, or a session of its job (`job_id`), that began in between is that
# run's, and it is over.
_ended: dict | None = None


def reset() -> None:
    """Forget the last start and note (for tests)."""
    global _started, _note, _seen_running, _failed_at, _ended
    with _state_lock:
        _started = _note = _seen_running = _failed_at = _ended = None
    repo_scan_outcome.reset()


def _loads_scan(job: dict) -> bool:
    """Whether the cron list names the scan's skill for a job."""
    return repos.SCAN_SKILL in job.get("skills", ())


def _named_as_documented(job: dict) -> bool:
    """Whether a job has the very name REPO_SCAN.md gives the scan jobs, alone
    or with when it runs: "Repo bug scan (5 am)"."""
    return bool(SCAN_JOB_NAME_RE.fullmatch((job.get("name") or "").strip()))


def _named_as_scan(job: dict) -> bool:
    """Whether a job (or a running task, by its job's name) has that name with
    anything in brackets after it: "Repo bug scan (my laptop)"."""
    name = (job.get("name") or "").strip().casefold()
    return any(name == known or name.startswith(f"{known} (") for known in SCAN_JOB_NAMES)


def _does_scan(job: dict, stored: dict[str, dict]) -> bool | None:
    """Whether a job with the scan's name does scan, by what it is now: it
    loads the skill, or its prompt in Hermes's store (`stored`) names it. Not
    when it shows other skills, or its prompt doesn't: a job can be given
    another task and keep its name. None when nothing tells."""
    if _loads_scan(job):
        return True
    prompt = stored.get(job["id"], {}).get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return bool(SCAN_IN_PROMPT_RE.search(prompt))
    return False if job.get("skills") else None


def _scan_jobs(jobs: list[dict]) -> list[dict]:
    """The scan jobs of `jobs`, each told by itself, whatever else is listed:
    one that loads the scan's skill, whatever its name, or that has the name
    REPO_SCAN.md gives them. That one may load the skill by its prompt alone,
    which the list doesn't show. When none is listed with the skill, also
    those that are nearly named so: "Repo bug scan (weekdays 5 am)" is a scan
    then, and "Repo bug scan (weekly summary mail)" may be another job where
    the scans show their skill. Never one that only mentions the scan:
    "Publish Repo bug scan summary" is another job. Nor one that kept the name
    but does something else now (_does_scan). The runs of all of these are
    scans, for whether one runs and for how the last one ended."""
    named = _named_as_documented if any(_loads_scan(job) for job in jobs) else _named_as_scan
    found = [job for job in jobs if _loads_scan(job) or named(job)]
    if all(_loads_scan(job) for job in found):
        return found
    stored = tasks.stored_jobs()
    return [job for job in found if _does_scan(job, stored) is not False]


def scan_job(jobs: list[dict]) -> dict | None:
    """The job a press starts: a scan job that is switched on before a paused
    one, the first listed of those. In this order, whichever are on: one with
    the scan's name that is known to scan (_does_scan); one that loads the
    scan's skill and no other; one of which only the name says so, and which
    may do something else by now; one that does more than scan ("Weekly
    digest"). Of those with the name, a documented one before a nearly named
    one."""
    found = _scan_jobs([job for job in jobs if not job.get("read_only")])
    stored = {} if all(_loads_scan(job) for job in found) else tasks.stored_jobs()
    named = [job for job in found if _named_as_documented(job)] + [
        job for job in found if _named_as_scan(job) and not _named_as_documented(job)]
    known = [job for job in named if _does_scan(job, stored)]
    found = (
        [job for job in known if _named_as_documented(job)] or known
        or [job for job in found if job.get("skills") == [repos.SCAN_SKILL]]
        or [job for job in named if _named_as_documented(job)] or named or found)
    # One whose id is listed twice only when there is no other: _start refuses it.
    found = [job for job in found if not job.get("ambiguous")] or found
    return next((job for job in found if job.get("state") == "active"), found[0] if found else None)


def _lock_began() -> float | None:
    """When the scan began that Hermes's lock says is running, however long
    ago; None when it says none is (or it is unreadable or not there)."""
    path = repos.REPO_SCANS_DIR / LOCK_NAME
    try:
        lock = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(lock, dict) or lock.get("running") is not True:
        return None
    try:
        return datetime.fromisoformat(str(lock.get("started_at") or "").replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        # No time to go by: the file's own.
        try:
            return path.stat().st_mtime
        except OSError:
            return None


def _lock_started_at(now: float) -> float | None:
    """When the scan Hermes's lock says is running started, None when it
    says none is, or the lock is stale (_lock_began)."""
    started = _lock_began()
    if started is None or now - started >= LOCK_STALE_AFTER_S or started - now > LOCK_AHEAD_S:
        return None
    return min(started, now)


def _lock_released_since(since: float) -> bool:
    """Whether Hermes's lock says a scan ended after `since`."""
    try:
        lock = json.loads((repos.REPO_SCANS_DIR / LOCK_NAME).read_text())
        return datetime.fromisoformat(str(lock["finished_at"]).replace("Z", "+00:00")).timestamp() >= since
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False


def _lock_passed_on(began: float, ends: dict[str, float], active_at: float | None = None) -> bool:
    """Whether the lock is no longer that of the scan that began at `began`
    (a scan takes it within START_GRACE_S): the dashboard has released it, or
    a later scan has had it and ended on record since (`ends`). Released with
    no such end, it may be that scan's own doing: it is about to end. Nor is it
    passed on by what that scan itself writes into it as it goes (the repos it
    has scanned): it still says when that scan took it. Unless it was another
    that took it so soon after: the scan had last shown itself (`active_at`)
    before the lock was taken, and it was let go of by one whose session was
    open all that time (_had_by_another)."""
    path = repos.REPO_SCANS_DIR / LOCK_NAME
    try:
        lock, written_at = json.loads(path.read_text()), path.stat().st_mtime
    except (OSError, ValueError):
        return False
    if not isinstance(lock, dict):
        return False
    taken_at = repo_scan_outcome.timestamp(lock.get("started_at"))
    if "released_by" not in lock and taken_at is not None and taken_at <= began + START_GRACE_S:
        return (lock.get("running") is False and active_at is not None and active_at < taken_at
                and _had_by_another(taken_at, written_at))
    return written_at > began + START_GRACE_S and (
        "released_by" in lock or any(ended_at >= written_at for ended_at in ends.values()))


def _had_by_another(taken_at: float, written_at: float) -> bool:
    """Whether a scan has a session in state.db that was open when the lock
    was taken and has closed since the lock was last written: that scan had
    it, not one whose session is still open."""
    ids = [job["id"] for job in _scan_jobs(tasks.load_cron_jobs()[0])]
    runs, _error = tasks.load_recent_cron_runs(taken_at - LOCK_STALE_AFTER_S, ids)
    return any(run["started_at"] <= taken_at and run["ended_at"] is not None
               and run["ended_at"] >= int(written_at) for run in runs)


def _scan_tasks() -> tuple[list[dict], bool]:
    """The running runs of a scan job (state.db), and whether that list can
    be trusted to be all of them: not when state.db can't be read, nor while
    a cron run is open that may be a scan (its job can't be named, or there
    is no cron list to look the job up in)."""
    running, error = tasks.load_running_tasks()
    found = []
    if running:
        # A running task doesn't say what skills its job loads: the listed job
        # does. One whose job isn't listed any more goes by its name.
        jobs, error = tasks.load_cron_jobs()
        listed = {job["id"] for job in jobs}
        scans = {job["id"] for job in _scan_jobs(jobs)}
        found = [task for task in running
                 if task["job_id"] in scans or (task["job_id"] not in listed and _named_as_scan(task))]
    unnamed = any(not task.get("job_id") for task in running)
    return found, error is None and not unnamed


def _start_counts(started: dict, now: float) -> bool:
    """Whether the start made here still counts as a running scan: while the
    CLI it left running still runs the job, and for the grace a run Hermes
    took on itself needs to show."""
    if started["cli_running"]:
        return now - started["at"] < LOCK_STALE_AFTER_S
    return now - started["grace_from"] < START_GRACE_S


def _own_ended(began: float, job_id: str | None = None) -> bool:
    """Whether what began at `began` is of the start made here whose CLI has
    ended: the scan that CLI ran is over, whatever it left behind. A session
    says of which job it is (`job_id`): the other scan job's, which the
    schedule began meanwhile, is a scan of its own. The lock names none."""
    with _state_lock:
        ended = _ended
    return (ended is not None and job_id in (None, ended["job_id"])
            and ended["at"] - OWN_START_SLACK_S <= began <= ended["exit"])


def _last_recorded_ends() -> tuple[dict[str, float], bool]:
    """When each scan job's last run ended, as the cron list has it, and
    whether there is such a list to go by."""
    jobs, error = tasks.load_cron_jobs()
    ends = {}
    for job in _scan_jobs(jobs):
        ended_at = repo_scan_outcome.timestamp(job.get("last_run"))
        if ended_at is not None:
            ends[job["id"]] = ended_at
    return ends, error is None


def _scans_written_at() -> float | None:
    """When anything was last written into the scans folder: a scan file,
    or one of the files a run keeps in a folder beside them. None when that
    can't be told."""
    newest = 0.0
    try:
        folders = [str(repos.REPO_SCANS_DIR)]
        with os.scandir(repos.REPO_SCANS_DIR) as entries:
            folders += [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        for folder in folders:
            newest = max(newest, os.stat(folder).st_mtime)
            with os.scandir(folder) as entries:
                for entry in entries:
                    newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    except OSError:
        return None
    return newest


def _signs(now: float) -> tuple[list[float], float | None]:
    """What Hermes shows of a scan: when each sign of a running one began (a
    run of a scan job open in state.db, the lock), and when the scan began
    that is over but left such a sign behind (None when none did).

    A session is a dead scan's when the CLI started here for its job has
    ended, when the cron list has an end of its job's run from after it began,
    or when it has shown nothing for DEAD_IDLE_S and neither has the scans
    folder, or what is written there is a later scan's: one is open, or the
    lock has passed on (_lock_passed_on). The lock tells nothing more while a
    scan's session is open: it is that scan's, or was left behind before it.
    With none open it is a dead scan's when the CLI started here has ended, a
    scan run has ended on record since it was written, or nothing was written
    into the scans folder for DEAD_IDLE_S. When it can't be told which scans
    run (_scan_tasks), it stands as it reads."""
    running, trusted = _scan_tasks()
    lock = _lock_started_at(now)
    ends, listed = _last_recorded_ends() if running or lock is not None else ({}, True)
    written_at = None

    def quiet(began: float) -> bool:
        nonlocal written_at
        if written_at is None:
            written_at = _scans_written_at() or now  # can't be told: not quiet
        return now - max(written_at, began) >= DEAD_IDLE_S

    live, dead = [], []
    for task in running:  # newest first
        began = now - task["elapsed_s"]
        idle = task.get("idle_s")
        over = (_own_ended(began, task["job_id"]) or ends.get(task["job_id"], 0) >= began
                or (idle is not None and idle >= DEAD_IDLE_S
                    and (live or quiet(began) or _lock_passed_on(began, ends, now - idle))))
        (dead if over else live).append(began)
    if lock is not None and not live:
        over = trusted and (_own_ended(lock) or (
            listed and (any(ended_at >= lock for ended_at in ends.values()) or quiet(lock))))
        (dead if over else live).append(lock)
    return live, (min(dead) if dead else None)


def _running(now: float) -> tuple[float | None, float | None, float | None]:
    """When the scan that is running started, None when none is; the same
    going only by what Hermes shows of it, not by a start made here; and
    when the scan began that left a sign behind though it is over (_signs)."""
    shown, died = _signs(now)
    with _state_lock:
        started = _started
    starts = shown + ([started["at"]] if started is not None and _start_counts(started, now) else [])
    return (min(starts) if starts else None), (min(shown) if shown else None), died


def running_since(now: float | None = None) -> float | None:
    """When the scan that is running started, None when none is."""
    return _running(time.time() if now is None else now)[0]


def _ago(since: float, now: float) -> str:
    # To the second: a start reckoned back from an age (now - 240 s) comes
    # out a hair under it, and "4 min" read "3 min".
    minutes = round(max(0, now - since)) // 60
    if minutes < 1:
        return "started just now"
    if minutes < 120:
        return f"started {minutes} min ago"
    return f"started {minutes // 60} h ago"


def _new_note(message: str, kind: str, while_running: bool | None) -> dict:
    """A note as _note keeps it. `while_running` None: shown whether or not
    a scan runs."""
    return {"message": message, "kind": kind, "while_running": while_running, "at": time.time()}


def _set_note(message: str, kind: str, while_running: bool) -> dict:
    """Keep what a press (or a scan's end) came to. `kind` is ok, info or
    warn; a note of a running scan isn't shown once it has ended, nor one of
    an idle page once a scan runs."""
    global _note
    note = _new_note(message, kind, while_running)
    with _state_lock:
        _note = note
    return note


def _recent_note(running: bool, now: float) -> dict | None:
    with _state_lock:
        note = _note
    if note is None or now - note["at"] > NOTE_TTL_S or note["while_running"] not in (None, running):
        return None
    return note


def scan_state() -> dict:
    """What the Repos page shows of the scan: whether one runs (the button is
    off and the page polls) and the note under the summary."""
    return _scan_state(fresh=False)[0]


def _scan_state(fresh: bool) -> tuple[dict, dict | None]:
    """scan_state, and how the last scan ended when none runs (_outcome)."""
    global _seen_running, _note
    now = time.time()
    since, shown, died = _running(now)
    running = since is not None
    if shown is not None:
        with _state_lock:
            if _failed_at is None or shown > _failed_at:
                _seen_running = now
                if _started is not None:
                    _started["shown"] = True
                # What an earlier scan came to ("did not start", "failed")
                # must not be read as this one's once it has ended.
                if _note is not None and _note["while_running"] is not True and _note["at"] <= now:
                    _note = None
    outcome = told = None
    if not running:
        _end_queued_start(now)
        outcome, told = _outcome(now, died, fresh)
        if (outcome is not None and outcome["kind"] == "ending"
                and not _own_ended(outcome["started_at"], outcome["job_id"])):
            # Hermes is about to record how it ended. Told now, that would be
            # how the run before it did: until then the scan goes on running.
            # (Not one whose CLI has ended: it does so after that record.)
            running, since, outcome = True, outcome["started_at"], None
    note = _recent_note(running, now)
    if running:
        if note is None:
            note = {"message": f"A scan is running ({_ago(since, now)}). Scan now is off until it finishes.",
                    "kind": "warn"}
    # Hermes's own account of a run that failed says more than the end of the
    # CLI's output, which is all its note has.
    elif told is not None and (note is None or _same_run(note, outcome)):
        note = told
    return {"running": running, "note": note, "poll_s": POLL_S}, outcome


def _same_run(note: dict, outcome: dict) -> bool:
    """Whether `note` is that of a start made here whose run failed, and
    `outcome` is Hermes's record of that run's failure."""
    began = note.get("run_started_at")
    return (began is not None and outcome["kind"] == "failed"
            and outcome["ended_at"] >= began - OWN_START_SLACK_S)


def _scan_runs(scan_jobs: list[dict], now: float) -> tuple[list[dict], str | None]:
    """The scan jobs' runs in state.db, from the last one on record on
    however long ago that was, and why they can't be read (None: they are)."""
    since = now - repo_scan_outcome.RUNS_SINCE_S
    last = repo_scan_outcome.last_recorded_run(scan_jobs)
    if last is not None:
        since = min(since, last["ended_at"] - repo_scan_outcome.RUN_MAX_S)
    return tasks.load_recent_cron_runs(since, [job["id"] for job in scan_jobs])


def _list_is_behind(scan_jobs: list[dict], runs: list[dict] | None, now: float) -> bool:
    """Whether the cached cron list can't tell how the last scan ended: it is
    outdated, or from before Hermes had recorded the end of that scan."""
    run = repo_scan_outcome.unrecorded_run(scan_jobs, runs)
    return any(job.get("outdated") for job in scan_jobs) or (
        run is not None and scan_jobs[0].get("listed_at", now) < run["ended_at"] + repo_scan_outcome.RECORD_WAIT_S)


def _died_last(died: float | None, runs: list[dict], now: float) -> float | None:
    """When the scan began that left its session or its lock behind last,
    None when none did. `died` is what _signs says, which looks no further
    back than a scan may still run: a session open for longer than
    tasks.RUNNING_STALE_AFTER_S and a lock older than LOCK_STALE_AFTER_S
    keep nothing off any more, but go on telling that a scan never ended.
    Until when is judge's to say: a scan that has ended on record since."""
    starts = [run["started_at"] for run in runs
              if run["ended_at"] is None and now - run["started_at"] >= tasks.RUNNING_STALE_AFTER_S]
    lock = _lock_began()
    if lock is not None and now - lock < LOCK_STALE_AFTER_S:
        lock = None  # _signs has judged it
    for sign in (died, lock):
        # A scan takes its lock a moment after its session has opened: that
        # says better when it began.
        if sign is not None and not any(began <= sign <= began + START_GRACE_S for began in starts):
            starts.append(sign)
    return max(starts, default=None)


def _outcome(now: float, died: float | None, fresh: bool) -> tuple[dict | None, dict | None]:
    """How the last scan ended (repo_scan_outcome.judge), and the note that
    tells of it when that wasn't well: it stays until the next scan starts.
    `fresh`: from a cron list made now, for a scan that has only just ended.
    Nothing here may keep the page from showing: what can't be worked out is
    left unsaid."""
    try:
        jobs, error = tasks.load_cron_jobs()
        scan_jobs = _scan_jobs(jobs)
        runs, runs_error = _scan_runs(scan_jobs, now)
        if fresh or (not error and _list_is_behind(scan_jobs, runs, now)):
            jobs, error = tasks.load_current_cron_jobs()
            scan_jobs = _scan_jobs(jobs)
            runs, runs_error = _scan_runs(scan_jobs, now)
        if not scan_jobs and died is None:
            return None, None
        if scan_jobs:
            died = _died_last(died, runs, now)
        listing = repos.list_repos()
        run = repo_scan_outcome.unrecorded_run(scan_jobs, runs) or repo_scan_outcome.last_recorded_run(scan_jobs)
        if run is not None and listing["listed_at"] is not None and listing["listed_at"] < run["ended_at"]:
            # GitHub's list is from before that scan ended: a repo it
            # scanned at a newer commit would read "changed since scan".
            repos._owned_repos.cache_clear()
            listing = repos.list_repos()
        outcome = repo_scan_outcome.judge(now, scan_jobs, None if runs_error else runs, listing, died)
        if outcome is None or outcome["kind"] in ("finished", "ending"):
            return outcome, None
        if (outcome["kind"] == "died" and died is not None and now - died >= LOCK_STALE_AFTER_S
                and listing["listed_at"] is not None and not listing["counts"]["waiting"]):
            return outcome, None  # an old lock nothing released, and nothing left to scan
        names, more = repo_scan_outcome.waiting(listing)
        return outcome, {
            "message": repo_scan_outcome.message(outcome, now),
            "kind": "info" if outcome["kind"] == "unsure" else "warn",
            "waiting": names, "more": more, "next_scan": repo_scan_outcome.next_scan(scan_jobs, now),
        }
    except Exception:  # noqa: BLE001 (see the docstring)
        logger.exception("Couldn't work out how the last repo scan ended")
        return None, None


def _end_queued_start(now: float) -> None:
    """Once a start's time to show itself is over and nothing runs: say that
    a run Hermes only queued did not start, unless it was seen, or state.db
    or Hermes's lock shows that it ran with no page open to see it."""
    global _started, _seen_running
    with _state_lock:
        started = _started
        if started is None or _start_counts(started, now):
            return  # none, or one made since the caller looked
        _started = None
    if started["shown"] or started["cli_running"]:
        return
    runs, _error = tasks.load_recent_cron_runs(started["at"] - OWN_START_SLACK_S, [started["job_id"]])
    if runs or _lock_released_since(started["at"]):
        with _state_lock:
            _seen_running = now
    elif now - started["grace_from"] <= START_GRACE_S + SEEN_RUNNING_S:
        # Later than that, it may have run with no page open to see it.
        _set_note("The scan did not start. Hermes queued it, but no run showed up within "
                  f"{START_GRACE_S // 60} minutes. You can press Scan now again.", "warn", False)


def scan_ended() -> dict:
    """scan_state for the poll of a page that showed a scan running. Once it
    has ended, `ended` has the page load its list again. When this process
    saw that scan running, the note says it finished and GitHub is asked
    afresh for that list. Not otherwise: the address answers anyone who asks,
    and asked with no scan about (a check after a deploy did), it used to put
    "Scan finished at 17:19" on every Repos page for five minutes."""
    global _seen_running
    now = time.time()
    with _state_lock:
        seen = _seen_running is not None and now - _seen_running <= SEEN_RUNNING_S
    # A scan that was seen and may just have ended is judged by a cron list
    # made now: the cached one may not have its end yet.
    state, outcome = _scan_state(fresh=seen)
    if state["running"]:
        return state
    with _state_lock:
        seen, _seen_running = _seen_running, None
    if seen is not None and time.time() - seen <= SEEN_RUNNING_S:
        if state["note"] is None:
            state["note"] = _set_note(repo_scan_outcome.finished_message(outcome, time.time()), "ok", False)
        repos._owned_repos.cache_clear()
    return {**state, "ended": True}


def _forget_start(token: object) -> None:
    global _started
    with _state_lock:
        if _started is not None and _started["token"] is token:
            _started = None


def _run_ended(token: object, error: str | None = None, queued: bool = False) -> None:
    """The CLI that ran the start `token` has ended: without an error, or
    with one, which the page then shows instead of "Scan finished". `queued`:
    the run is in Hermes's own hands (tasks' _late_run_end). It is yet to show
    itself and has the grace for it from now, or, with an error, it is another
    one than this start, which was never made."""
    global _started, _seen_running, _failed_at, _note, _ended
    now = time.time()
    with _state_lock:
        if _started is None or _started["token"] is not token:
            return
        if queued and error is None:
            _started.update(grace_from=now, cli_running=False)
            return
        start, _started = _started, None
        if queued:
            _note = _new_note(f"No scan started. {error}", "warn", False)
            return
        # Whatever that run left behind (its lock, its session) is no
        # running scan from here on (_signs). Not so what began while Hermes
        # queued a run or refused one: that is a scan of its own.
        _ended = {"job_id": start["job_id"], "at": start["at"], "exit": now}
        if error is None:
            _seen_running = now
            return
        _seen_running, _failed_at = None, now
        _note = {**_new_note(f"The scan failed: {output_tail(error, ERROR_MAX)}", "warn", None),
                 "run_started_at": start["at"]}


def _already_running(since: float, now: float) -> dict:
    """The answer to a press while the scan that started at `since` runs."""
    _set_note(f"A scan is already running ({_ago(since, now)}). "
              "A second one can't start until it finishes.", "warn", True)
    return scan_state()


def start_scan(run) -> dict:
    """A press of "Scan now": start the scan job unless a scan is running or
    there is nothing to scan, and say which. `run(job_id, on_exit)` runs the
    cron job as the Tasks card does (tasks' run_cron_job) and answers
    (message, ok, under_way): the card's note, whether it went as asked, and
    whether the run is under way (True: in the CLI, and on_exit is called when
    that ends, as _run_ended is; None: Hermes took it on; False: no).
    Answers scan_state() as it is afterwards."""
    if not _start_lock.acquire(blocking=False):
        # Another press is looking or starting right now.
        note = _set_note("A scan is already being started. A second one can't start until it finishes.",
                         "warn", True)
        return {"running": True, "note": note, "poll_s": POLL_S}
    try:
        now = time.time()
        since = running_since(now)
        if since is not None:
            return _already_running(since, now)
        # What changed is asked of GitHub now, not of a list up to 15 min old.
        repos._owned_repos.cache_clear()
        listing = repos.list_repos()
        return {**_start(listing, run), "relisted": True}
    finally:
        _start_lock.release()


def _lock_as_it_is() -> tuple | None:
    """Hermes's lock as the file is right now, to tell later whether it is
    still the same one: any scan that takes it writes it anew. None when
    there is none, or it can't be read."""
    path = repos.REPO_SCANS_DIR / LOCK_NAME
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, path.read_bytes()
    except OSError:
        return None


def _release_dead_lock(judged: tuple | None, now: float) -> tuple[str | None, bool]:
    """Write Hermes's lock as released when it still says a scan is running:
    the caller found that none is, so the scan that wrote it is over
    (_signs). Hermes's procedure obeys the lock for LOCK_STALE_AFTER_S, and a
    scan started now would stop at it. Only the lock the caller judged
    (`judged`, _lock_as_it_is from before it looked) is a dead scan's: one
    that has changed since is that of a scan that has just begun. Answers why
    it couldn't be written, None when it was or there was nothing to release,
    and whether another scan has the lock now."""
    began = _lock_started_at(now)
    if began is None:
        return None, False
    path = repos.REPO_SCANS_DIR / LOCK_NAME
    released = {
        "running": False,
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "released_by": "Hermes OS dashboard: the scan that wrote this lock ended without releasing it",
    }
    # Written whole beside it, then moved over it, as the scan files are.
    draft = path.with_name(f"{LOCK_NAME}.dashboard-tmp")
    try:
        draft.write_text(json.dumps(released, indent=2) + "\n")
        # Compared last, right before the move: Hermes takes the lock with a
        # plain write, so nothing here can keep it from doing so in between.
        taken = _lock_as_it_is() != judged
        if not taken:
            os.replace(draft, path)
            logger.warning("Released the repo scan lock a dead scan left (it began %s)",
                           datetime.fromtimestamp(began).isoformat(timespec="seconds"))
            return None, False
        error = None
    except OSError as e:
        taken, error = False, str(e)[:200]
    try:
        draft.unlink()
    except OSError:
        pass
    return error, taken


def _start(listing: dict, run) -> dict:
    """start_scan once no scan was running, with GitHub's list as it is now."""
    global _started, _seen_running, _failed_at, _note
    if listing["offline"]:
        why = (f"there is no GITHUB_TOKEN in {repos.HOME_SHOWN}/.env." if listing["token_missing"]
               else (listing["error"] or "GitHub couldn't be asked."))
        _set_note(f"No scan started: can't tell what changed. {why}", "warn", False)
        return scan_state()
    waiting = listing["counts"]["waiting"]
    if not waiting:
        _set_note("Nothing to do · every repo is already scanned at its latest commit.", "info", False)
        return scan_state()
    jobs, error = tasks.load_current_cron_jobs()
    if error:
        _set_note(f"No scan started: couldn't list Hermes's cron jobs. {error}", "warn", False)
        return scan_state()
    job = scan_job(jobs)
    if job is None:
        # One that has the name was left out for what it does now (_does_scan).
        other = next((job["name"].strip() for job in jobs
                      if _named_as_documented(job) and not job.get("read_only")), None)
        why = (f'Hermes\'s "{other}" cron job does something else now.' if other
               else 'Hermes has no "Repo bug scan" cron job.')
        _set_note(f"No scan started: {why} deploy/REPO_SCAN.md has the prompt that sets it up.", "warn", False)
        return scan_state()
    if job.get("ambiguous"):
        _set_note(f"No scan started: the scan job is {job['id']}, but {tasks.AMBIGUOUS_JOB}.",
                  "warn", False)
        return scan_state()
    if repos.scan_skill_works_elsewhere():
        _set_note(f"No scan started: Hermes's {repos.SCAN_SKILL} skill works in ~/.hermes, and this page shows "
                  f"{repos.HOME_SHOWN}. deploy/REPO_SCAN.md says how to set it up for that home.", "warn", False)
        return scan_state()
    if repos.clones_shared_without_lock():
        _set_note(f"No scan started: {repos.HOME_SHOWN}/repo-cache is the one in ~/.hermes, where that home's own "
                  "scans work under a lock this page doesn't see. deploy/REPO_SCAN.md says what to link, or to keep "
                  "apart.", "warn", False)
        return scan_state()
    # Looked at again: GitHub and the cron list took seconds to answer, and a
    # scheduled scan may have begun meanwhile.
    now = time.time()
    held = _lock_as_it_is()  # before the look, which is about this lock then
    since = running_since(now)
    if since is not None:
        return _already_running(since, now)
    # No scan runs, so a lock that still says one does is a dead scan's:
    # Hermes's procedure would stop at it.
    error, taken = _release_dead_lock(held, now)
    if taken:
        now = time.time()
        return _already_running(running_since(now) or now, now)
    if error:
        _set_note(f"No scan started: the scan before this one left its lock behind, and it couldn't be "
                  f"released ({error}). Hermes won't scan while {repos.HOME_SHOWN}/repo-scans/{LOCK_NAME} "
                  'says "running".', "warn", False)
        return scan_state()
    # Marked before the start: a press that comes while the CLI starts
    # finds a scan running.
    token = object()
    with _state_lock:
        # cli_running: None until `run` or the CLI's end tells.
        _started = {"job_id": job["id"], "at": now, "grace_from": now, "token": token, "cli_running": None,
                    "shown": False}
        _seen_running = _failed_at = None
    try:
        message, ok, under_way = run(job["id"], partial(_run_ended, token))
    except Exception:
        _forget_start(token)
        raise
    if under_way:
        with _state_lock:
            # Unless the CLI has ended already: _run_ended forgot the start, or
            # knows that Hermes only queued the run.
            if _started is not None and _started["token"] is token and _started["cli_running"] is None:
                _started["cli_running"] = True
    if not ok or under_way is False:
        _forget_start(token)
        if not ok:
            # Seen running by another tab before it failed: not one to call finished.
            with _state_lock:
                _seen_running = None
        _set_note(message if ok else f"No scan started. {message}", "ok" if ok else "warn", False)
        return scan_state()
    note = _new_note(f"Scan started · {waiting} {'repo' if waiting == 1 else 'repos'} waiting, up to "
                     f"{repos.SCANS_PER_RUN} per run. This page updates when it finishes.", "ok", True)
    with _state_lock:
        # Not over the note of a run that has failed already (_run_ended).
        if _started is not None and _started["token"] is token:
            _note = note
    return scan_state()
