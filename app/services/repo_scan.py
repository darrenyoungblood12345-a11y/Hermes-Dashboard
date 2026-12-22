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

What a press came to is kept as the page's note for NOTE_TTL_S, so a reload
still shows it.
"""
import json
import threading
import time
from datetime import datetime

from app.hermes_cli import output_tail
from app.services import repos, tasks

# A scan job, by its name: REPO_SCAN.md's prompt names them "Repo bug scan
# (11:30 pm)" and "Repo bug scan (5 am)" and has them load the repo-bug-scan
# skill. `hermes cron list` prints no skill this reads, so the name it is.
SCAN_JOB_WORDS = ("repo bug scan", "repo-bug-scan")
LOCK_NAME = ".scan-lock.json"
# The procedure's own rule: a lock older than this is a scan that died.
LOCK_STALE_AFTER_S = 3 * 3600
# A lock stamped later than now by more than this is another clock's, not a scan.
LOCK_AHEAD_S = 5 * 60
# From a start until the run shows in state.db or in Hermes's lock: the CLI
# takes ~2 s to start, a run handed to the scheduler waits for its next tick
# (a minute), and the agent then has to open its session and write the lock.
START_GRACE_S = 3 * 60
NOTE_TTL_S = 5 * 60
# A failed run's error in the note is this long at most (its end).
ERROR_MAX = 300
# "Scan finished" is said only for a scan this process saw running within
# this long: the poll of a page comes every POLL_S, a hidden tab's less often.
SEEN_RUNNING_S = 10 * 60
# The poll of a page that shows a scan running.
POLL_S = 15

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


def reset() -> None:
    """Forget the last start and note (for tests)."""
    global _started, _note, _seen_running, _failed_at
    with _state_lock:
        _started = _note = _seen_running = _failed_at = None


def _scan_jobs(jobs: list[dict]) -> list[dict]:
    """The scan jobs of `jobs` (or of the running tasks, by their job's
    name): those named as REPO_SCAN.md names them, "Repo bug scan (5 am)".
    Only when there is none, those with the words anywhere in their name (a
    job renamed by hand): "Publish Repo bug scan summary" is another job."""
    documented, mentioned = [], []
    for job in jobs:
        name = (job.get("name") or "").strip().casefold()
        if any(name == words or name.startswith(f"{words} (") for words in SCAN_JOB_WORDS):
            documented.append(job)
        elif any(words in name for words in SCAN_JOB_WORDS):
            mentioned.append(job)
    return documented or mentioned


def scan_job(jobs: list[dict]) -> dict | None:
    """The job a press starts: a scan job that is switched on before a paused
    one, the first listed of those."""
    found = _scan_jobs([job for job in jobs if not job.get("read_only")])
    # One whose id is listed twice only when there is no other: _start refuses it.
    found = [job for job in found if not job.get("ambiguous")] or found
    return next((job for job in found if job.get("state") == "active"), found[0] if found else None)


def _lock_started_at(now: float) -> float | None:
    """When the scan Hermes's lock says is running started, None when it
    says none is (or the lock is stale, unreadable or not there)."""
    path = repos.REPO_SCANS_DIR / LOCK_NAME
    try:
        lock = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(lock, dict) or lock.get("running") is not True:
        return None
    try:
        started = datetime.fromisoformat(str(lock.get("started_at") or "").replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        # No time to go by: the file's own.
        try:
            started = path.stat().st_mtime
        except OSError:
            return None
    if now - started >= LOCK_STALE_AFTER_S or started - now > LOCK_AHEAD_S:
        return None
    return min(started, now)


def _lock_released_since(since: float) -> bool:
    """Whether Hermes's lock says a scan ended after `since`."""
    try:
        lock = json.loads((repos.REPO_SCANS_DIR / LOCK_NAME).read_text())
        return datetime.fromisoformat(str(lock["finished_at"]).replace("Z", "+00:00")).timestamp() >= since
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False


def _session_started_at(now: float) -> float | None:
    """When the oldest running run of a scan job started (state.db), None
    when none runs or it can't be told (the lock still can)."""
    running = _scan_jobs(tasks.load_running_tasks()[0])
    if running:
        # What runs may only mention the scan, while the scan job itself
        # doesn't run: the listed jobs tell.
        listed = _scan_jobs(tasks.load_cron_jobs()[0] + running)
        running = [task for task in running if task in listed]
    starts = [now - task["elapsed_s"] for task in running]
    return min(starts) if starts else None


def _start_counts(started: dict, now: float) -> bool:
    """Whether the start made here still counts as a running scan: while the
    CLI it left running still runs the job, and for the grace a run Hermes
    took on itself needs to show."""
    return now - started["at"] < (LOCK_STALE_AFTER_S if started["cli_running"] else START_GRACE_S)


def _running(now: float) -> tuple[float | None, float | None]:
    """When the scan that is running started, None when none is; and the same
    going only by what Hermes shows of it, not by a start made here."""
    shown = [start for start in (_session_started_at(now), _lock_started_at(now)) if start is not None]
    with _state_lock:
        started = _started
    starts = shown + ([started["at"]] if started is not None and _start_counts(started, now) else [])
    return (min(starts) if starts else None), (min(shown) if shown else None)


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
    global _seen_running, _note
    now = time.time()
    since, shown = _running(now)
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
    if not running:
        _end_queued_start(now)
    note = _recent_note(running, now)
    if note is None and running:
        note = {"message": f"A scan is running ({_ago(since, now)}). Scan now is off until it finishes.",
                "kind": "warn"}
    return {"running": running, "note": note, "poll_s": POLL_S}


def _end_queued_start(now: float) -> None:
    """Once a start's time to show itself is over and nothing runs: say that
    a run Hermes only queued did not start, unless it was seen or Hermes's
    lock shows it ran and ended."""
    global _started, _seen_running
    with _state_lock:
        started = _started
        if started is None or _start_counts(started, now):
            return  # none, or one made since the caller looked
        _started = None
    if started["shown"] or started["cli_running"]:
        return
    if _lock_released_since(started["at"]):
        with _state_lock:
            _seen_running = now
    elif now - started["at"] <= START_GRACE_S + SEEN_RUNNING_S:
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
    state = scan_state()
    if state["running"]:
        return state
    with _state_lock:
        seen, _seen_running = _seen_running, None
    if seen is not None and time.time() - seen <= SEEN_RUNNING_S:
        if state["note"] is None:
            state["note"] = _set_note(
                f"Scan finished at {datetime.now().strftime('%H:%M')} · the list shows what it found.", "ok", False)
        repos._owned_repos.cache_clear()
    return {**state, "ended": True}


def _forget_start(token: object) -> None:
    global _started
    with _state_lock:
        if _started is not None and _started["token"] is token:
            _started = None


def _run_ended(token: object, error: str | None) -> None:
    """The CLI that ran the start `token` has ended: without an error, or
    with one, which the page then shows instead of "Scan finished"."""
    global _started, _seen_running, _failed_at, _note
    with _state_lock:
        if _started is None or _started["token"] is not token:
            return
        _started = None
        if error is None:
            _seen_running = time.time()
            return
        _seen_running, _failed_at = None, time.time()
        _note = _new_note(f"The scan failed: {output_tail(error, ERROR_MAX)}", "warn", None)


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
    whether the run is under way (True: in the CLI, which calls on_exit with
    None or its error when it ends; None: Hermes took it on; False: no).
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


def _start(listing: dict, run) -> dict:
    """start_scan once no scan was running, with GitHub's list as it is now."""
    global _started, _seen_running, _failed_at, _note
    if listing["offline"]:
        why = (f"there is no GITHUB_TOKEN in {repos.HOME_SHOWN}/.env." if listing["token_missing"]
               else (listing["error"] or "GitHub couldn't be asked."))
        _set_note(f"No scan started: can't tell what changed. {why}", "warn", False)
        return scan_state()
    # A scan file that can't be read as one is waiting too: a scan writes it anew.
    waiting = sum(repo["status"] in ("not_scanned", "changed", "unreadable") for repo in listing["repos"])
    if not waiting:
        _set_note("Nothing to do · every repo is already scanned at its latest commit.", "info", False)
        return scan_state()
    jobs, error = tasks.load_current_cron_jobs()
    if error:
        _set_note(f"No scan started: couldn't list Hermes's cron jobs. {error}", "warn", False)
        return scan_state()
    job = scan_job(jobs)
    if job is None:
        _set_note('No scan started: Hermes has no "Repo bug scan" cron job. '
                  "deploy/REPO_SCAN.md has the prompt that sets it up.", "warn", False)
        return scan_state()
    if job.get("ambiguous"):
        _set_note(f"No scan started: the scan job is {job['id']}, but {tasks.AMBIGUOUS_JOB}.",
                  "warn", False)
        return scan_state()
    # Looked at again: GitHub and the cron list took seconds to answer, and a
    # scheduled scan may have begun meanwhile.
    now = time.time()
    since = running_since(now)
    if since is not None:
        return _already_running(since, now)
    # Marked before the start: a press that comes while the CLI starts
    # finds a scan running.
    token = object()
    with _state_lock:
        _started = {"at": now, "token": token, "cli_running": False, "shown": False}
        _seen_running = _failed_at = None
    try:
        message, ok, under_way = run(job["id"], lambda error=None: _run_ended(token, error))
    except Exception:
        _forget_start(token)
        raise
    if under_way:
        with _state_lock:
            # Unless the CLI has ended already (_run_ended forgot the start).
            if _started is not None and _started["token"] is token:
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
