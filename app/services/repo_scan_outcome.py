"""How Hermes's last repo scan ended, for the note on the Repos page
(services/repo_scan.py): in full, with an error, partway with none, or
without any end on record. Scans the schedule started count as those from
"Scan now" do, and nothing is kept here: it is worked out from what Hermes
itself keeps, so it is still there after a restart of the dashboard.

- When a scan job's last run ended and with what status: `hermes cron list`
  (services/tasks.py). A failed run's status is its error, and a run that
  ran out of the Codex plan reads "RuntimeError: Codex provider quota
  exhausted (429); retry after 11211s." (Hermes 1.0) or "RuntimeError: HTTP
  429: The usage limit has been reached" (0.23).
- When that run started: its session in state.db. A session that has closed
  since the list's last end is a later scan's: Hermes records its end within
  moments (RECORD_WAIT_S), or never, when the run was cut off.
- What it got done: the scan files written between the two. What it left:
  the repos still waiting whose last push is older than its start, so a push
  made after a scan doesn't read as a scan that stopped early.
"""
import re
from datetime import datetime

from app.services import repos, tasks

# A run's session is looked for this far back from its end: no scan takes
# longer (the lock's own rule, repo_scan.LOCK_STALE_AFTER_S).
RUN_MAX_S = 3 * 3600
# A scan file counts as the run's when written from this long before its
# session opened (clocks) to this long after its end was recorded (Hermes
# records it once the reply is in).
WRITTEN_BEFORE_S = 5
WRITTEN_AFTER_S = 120
# The cron runs asked of state.db: the last of each scan job is in there.
RUNS_SINCE_S = 2 * 86400
# Hermes records how a run ended a moment after its session has closed (0.6
# and 2.0 s on 2026-12-22). A run without an end on record is given this long,
# as long as the page's poll takes to come again: it waits for it once.
RECORD_WAIT_S = 15
# The repos named as still waiting, at most.
WAITING_SHOWN = 6
# Of a failure's text in the note, at most.
SAID_MAX = 160

# Out of the plan's usage, in the words Hermes and Codex use for it.
USAGE_RE = re.compile(r"quota exhausted|usage[ _]limit|insufficient_quota", re.IGNORECASE)
CODEX_RE = re.compile(r"codex|the usage limit has been reached", re.IGNORECASE)
# When it is usable again: "retry after 11211s" (Hermes), or Codex's own
# resets_in_seconds and resets_at.
RETRY_AFTER_RE = re.compile(r"retry after (\d{1,7}) ?s\b", re.IGNORECASE)
RESETS_IN_RE = re.compile(r"resets_in_seconds\W{1,4}(\d{1,7})")
RESETS_AT_RE = re.compile(r"resets_at\W{1,4}(\d{9,11})")
# A failure the scan reported itself ([CRON_FAILURE]) starts with the repos
# that went well: the line to show is the first that tells of the trouble.
TELLING_RE = re.compile(
    r"error|fail|blocked|denied|refused|could ?n[o']t|cannot|can't|unable|time[d ]? ?out|limit|quota|exception",
    re.IGNORECASE)


def timestamp(value) -> float | None:
    """An ISO 8601 time as Hermes writes them, as seconds; None when it is none."""
    try:
        return datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def clock(at: float, now: float) -> str:
    """`at` as the note says it: "5:07 AM", with the day in front ("Dec 21,
    11:44 PM") when that isn't today."""
    moment = datetime.fromtimestamp(at)
    text = moment.strftime("%I:%M %p").lstrip("0")
    if moment.date() != datetime.fromtimestamp(now).date():
        text = f"{moment.strftime('%b')} {moment.day}, {text}"
    return text


def last_recorded_run(scan_jobs: list[dict]) -> dict | None:
    """The scan run that ended last, as the cron list has it: its job, when
    it ended, its status and the lines a failure's status goes on with."""
    last = None
    for job in scan_jobs:
        ended_at = timestamp(job.get("last_run"))
        if ended_at is not None and (last is None or ended_at > last["ended_at"]):
            last = {"job_id": job.get("id") or "", "ended_at": ended_at,
                    "status": job.get("last_status") or "ok", "output": job.get("last_output") or []}
    return last


def unrecorded_run(scan_jobs: list[dict], runs: list[dict] | None) -> dict | None:
    """The scan run whose session closed last, when the cron list has no end
    of it: its job's last run there ended before this one began, and no other
    scan has ended there since. None when the last scan's end is on record."""
    ends: dict[str, float] = {}
    for job in scan_jobs:  # an id can be listed twice (tasks.parse_cron_list)
        ends[job["id"]] = max(ends.get(job["id"], 0), timestamp(job.get("last_run")) or 0)
    missing = [run for run in runs or [] if run["ended_at"] is not None
               and run["job_id"] in ends and ends[run["job_id"]] < run["started_at"]]
    last = max(missing, key=lambda run: run["ended_at"], default=None)
    return last if last is not None and max(ends.values()) < last["ended_at"] else None


def _failure(run: dict, now: float) -> dict | None:
    """Why the run failed, None when it didn't: `usage` (the plan ran out,
    with when it resets if Hermes said) or what Hermes said of it. A scan
    whose result only wasn't delivered did scan."""
    status = tasks.FAILURE_STREAK_RE.sub("", run["status"]).strip()
    if status in tasks.LAST_RUN_FINE or "deliver" in status.casefold():
        return None
    lines = [status.removeprefix("error:").strip(), *(str(line).strip() for line in run["output"])]
    lines = [line for line in lines if line]
    text = "\n".join(lines)
    if USAGE_RE.search(text):
        resets_at = None
        if found := RESETS_AT_RE.search(text):
            resets_at = float(found.group(1))
        elif found := (RETRY_AFTER_RE.search(text) or RESETS_IN_RE.search(text)):
            resets_at = run["ended_at"] + int(found.group(1))
        return {"usage": True, "codex": bool(CODEX_RE.search(text)),
                "resets_at": resets_at if resets_at is not None and resets_at > now else None}
    said = next((line for line in lines if TELLING_RE.search(line)), lines[0] if lines else "it failed")
    if len(said) > SAID_MAX:
        said = said[:SAID_MAX - 1].rstrip() + "…"
    return {"usage": False, "said": said}


def _run_started_at(run: dict, runs: list[dict] | None) -> float | None:
    """When the run that ended at run["ended_at"] started: its job's newest
    session from before then. None when state.db doesn't show it."""
    starts = [
        r["started_at"] for r in runs or []
        if r["job_id"] == run["job_id"] and r["job_id"]
        and run["ended_at"] - RUN_MAX_S <= r["started_at"] <= run["ended_at"]
    ]
    return max(starts) if starts else None


def _scan_written_at(repo: dict) -> float | None:
    try:
        return repos.scan_path(repo["owner"], repo["name"]).stat().st_mtime
    except OSError:
        return None


def _counts(listing: dict, started_at: float | None, ended_at: float) -> dict | None:
    """What a run from `started_at` to `ended_at` got done and left: `done`
    scan files it wrote, of `planned` repos it had to scan (at most
    repos.SCANS_PER_RUN a run). None when that can't be told: its start
    isn't known, or GitHub can't say which repos wait."""
    if started_at is None or listing["offline"]:
        return None
    done = left = 0
    for repo in listing["repos"]:
        written_at = _scan_written_at(repo)
        written = written_at is not None and started_at - WRITTEN_BEFORE_S <= written_at <= ended_at + WRITTEN_AFTER_S
        if written and repo["status"] != "unreadable":
            done += 1
        elif repos.waits_for_scan(repo):
            pushed_at = timestamp(repo.get("pushed_at"))
            if pushed_at is not None and pushed_at < started_at:
                left += 1
    return {"done": done, "planned": min(repos.SCANS_PER_RUN, done + left)}


def judge(now: float, scan_jobs: list[dict], runs: list[dict] | None, listing: dict,
          died_started_at: float | None = None) -> dict | None:
    """How the last scan ended, None when Hermes has no scan run on record.
    `kind` is "finished", "failed" (with `failure`), "short" (it ended
    without an error but left repos it had to scan), "ending" (a run of
    `job_id` whose session has only just closed: how it ended is yet to be
    recorded) or "died" (no end of it is on record: its session closed longer
    ago than that, or a scan that started at `died_started_at` left its lock
    or its session behind, with no end of a scan since). `counts` is
    _counts's, or None."""
    run = last_recorded_run(scan_jobs)
    unrecorded = unrecorded_run(scan_jobs, runs)
    if unrecorded is not None:
        if now - unrecorded["ended_at"] < RECORD_WAIT_S:
            return {"kind": "ending", "job_id": unrecorded["job_id"], "started_at": unrecorded["started_at"],
                    "ended_at": None, "failure": None, "counts": None}
        run, died_started_at = None, max(died_started_at or 0, unrecorded["started_at"])
    if died_started_at is not None and (run is None or run["ended_at"] < died_started_at):
        return {"kind": "died", "started_at": died_started_at, "ended_at": None, "failure": None,
                "counts": _counts(listing, died_started_at, now)}
    if run is None:
        return None
    started_at = _run_started_at(run, runs)
    counts = _counts(listing, started_at, run["ended_at"])
    failure = _failure(run, now)
    kind = "failed" if failure else "short" if counts and counts["done"] < counts["planned"] else "finished"
    return {"kind": kind, "started_at": started_at, "ended_at": run["ended_at"], "failure": failure, "counts": counts}


def _scanned(counts: dict) -> str:
    return f"{counts['done']} of {counts['planned']} {'repo' if counts['planned'] == 1 else 'repos'} scanned"


def message(outcome: dict, now: float) -> str:
    """The note's sentence for a scan that didn't end well (`kind` failed,
    short or died)."""
    counts = outcome["counts"]
    if outcome["kind"] == "died":
        began = clock(outcome["started_at"], now)
        if counts and counts["planned"] and counts["done"] >= counts["planned"]:
            # It got through its repos and then went without a word.
            return f"The scan that started at {began} has no end on record · {_scanned(counts)}."
        scanned = f" · {_scanned(counts)}" if counts and counts["planned"] else ""
        return f"Scan stopped early{scanned} · it started at {began} and Hermes recorded no end for it."
    at = clock(outcome["ended_at"], now)
    if outcome["kind"] == "short":
        return f"Scan ended at {at} with {_scanned(counts)}. Hermes reported no error."
    failure = outcome["failure"]
    if failure["usage"]:
        why = "Codex usage limit reached" if failure["codex"] else "the model's usage limit was reached"
        if failure["resets_at"] is not None:
            why += f", resets at {clock(failure['resets_at'], now)}"
    else:
        why = f"Hermes said: {failure['said'].rstrip('.')}"
    if counts is None:
        return f"Scan stopped early at {at} · {why}."
    if not counts["planned"]:
        return f"Scan failed at {at} · {why}."
    if counts["done"] >= counts["planned"]:
        return f"Scan ended with an error at {at} · {_scanned(counts)} · {why}."
    return f"Scan stopped early at {at} · {_scanned(counts)} · {why}."


def finished_message(outcome: dict | None, now: float) -> str:
    """The note's sentence for a scan that ended well, as the page saw."""
    counts = outcome["counts"] if outcome and outcome["kind"] == "finished" else None
    at = clock(outcome["ended_at"] if counts else now, now)
    if counts and counts["done"]:
        return f"Scan finished at {at} · {_scanned(counts)}."
    return f"Scan finished at {at} · the list shows what it found."


def waiting(listing: dict) -> tuple[list[dict], int]:
    """The repos that wait for a scan, by name with their card's key (the
    first WAITING_SHOWN), and how many more there are. None offline: then
    nothing says which wait."""
    if listing["offline"]:
        return [], 0
    names = [{"name": repo["name"], "key": repo["key"]} for repo in listing["repos"]
             if repos.waits_for_scan(repo)]
    return names[:WAITING_SHOWN], max(0, len(names) - WAITING_SHOWN)


def next_scan(scan_jobs: list[dict], now: float) -> str | None:
    """When the schedule scans next ("11:30 PM"), None when no scan job is
    switched on with a run ahead."""
    ahead = [at for job in scan_jobs if job.get("state") == "active"
             and (at := timestamp(job.get("next_run"))) is not None and at > now]
    return clock(min(ahead), now) if ahead else None
