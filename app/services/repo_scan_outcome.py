"""How Hermes's last repo scan ended, for the note on the Repos page
(services/repo_scan.py): in full, with an error, partway with none, or
without any end on record. Scans the schedule started count as those from
"Scan now" do. It is worked out from what Hermes itself keeps, so it is still
there after a restart of the dashboard; only which repos the last run was
seen to scan and to leave is kept here (_seen), since later pushes and scans
change what the files and GitHub say of them.

- When a scan job's last run ended and with what status: `hermes cron list`
  (services/tasks.py). A failed run's status is its error, and a run that
  ran out of the Codex plan reads "RuntimeError: Codex provider quota
  exhausted (429); retry after 11211s." (Hermes 1.0) or "RuntimeError: HTTP
  429: The usage limit has been reached" (0.23).
- When that run started: its session in state.db. A session that has closed
  since the list's last end is a later scan's: Hermes records its end within
  moments (RECORD_WAIT_S), or never, when the run was cut off.
- What it got done: the repos whose scan file says it was scanned between the
  two (its scanned_at, not the file's time: "Ask Hermes to fix" writes its
  pull request into the same file). What it left: the repos still waiting
  whose last push is older than its start, so a push made after a scan
  doesn't read as a scan that stopped early.
"""
import re
from datetime import datetime

from app.services import repos, tasks

# A run's session is looked for this far back from its end: no scan takes
# longer (the lock's own rule, repo_scan.LOCK_STALE_AFTER_S).
RUN_MAX_S = 3 * 3600
# A scan is the run's when made from this long before its session opened (a
# scan's time can be written to the minute) to this long after its end was
# recorded (Hermes records it once the reply is in).
SCANNED_BEFORE_S = 60
SCANNED_AFTER_S = 120
# The scan jobs' runs asked of state.db go back this far, and to the last one
# on record when that ended before.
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

# The last judged run, as this process has seen it: when it started, the repos
# it scanned and the ones it left.
_seen: tuple[float, frozenset[str], frozenset[str]] = (0.0, frozenset(), frozenset())


def reset() -> None:
    """Forget the last judged run (for tests)."""
    global _seen
    _seen = (0.0, frozenset(), frozenset())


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


def _scanned_at(repo: dict) -> float | None:
    """When a repo was last scanned, by its scan file's own word. The file's
    time is only for a scan that has none to go by (none that can be read, a
    day without a time, one from after the file was written: the wrong zone):
    the file is written for other reasons too."""
    scan = repo["scan"]
    if not scan or scan["unreadable"]:
        return None
    written = scan["scanned_at_written"]
    at = timestamp(written)
    if at is not None and len(str(written).strip()) <= len("2026-12-24"):
        at = None
    try:
        file_at = repos.scan_path(repo["owner"], repo["name"]).stat().st_mtime
    except OSError:
        return at
    return at if at is not None and at <= file_at + SCANNED_AFTER_S else file_at


def _counts(listing: dict, started_at: float | None, ended_at: float) -> dict | None:
    """What a run from `started_at` to `ended_at` got done and left: `done`
    repos it scanned, `left` that still wait, and `planned`, how many it had to
    scan (_planned). A repo this process has seen it scan or leave stays so,
    whatever is pushed or scanned later. None when that can't be told: its
    start isn't known, or GitHub can't say which repos wait."""
    global _seen
    if started_at is None or listing["offline"]:
        return None
    seen_at, done, left = _seen
    if abs(seen_at - started_at) > SCANNED_BEFORE_S:  # another run's
        done, left = frozenset(), frozenset()
    in_run = (started_at - SCANNED_BEFORE_S, ended_at + SCANNED_AFTER_S)
    done |= {repo["full_name"] for repo in listing["repos"]
             if (at := _scanned_at(repo)) is not None and in_run[0] <= at <= in_run[1]}
    left = frozenset(
        repo["full_name"] for repo in listing["repos"]
        if repos.waits_for_scan(repo) and repo["full_name"] not in done
        and (repo["full_name"] in left
             or ((pushed_at := timestamp(repo.get("pushed_at"))) is not None and pushed_at < started_at)))
    _seen = started_at, done, left
    return {"done": len(done), "left": len(left), "planned": _planned(len(done), len(left), started_at)}


def _planned(done: int, left: int, started_at: float) -> int | None:
    """How many repos the run that began at `started_at` had to scan: all that
    waited, up to the limit it went by, or as many as it did scan (one Hermes
    let take more reads "3 of 3", not "3 of 2"). None when it left some and its
    limit isn't known: it may have done its all or not. No run was ever to
    take fewer than repos.SCANS_PER_RUN or more than repos.OLD_SCANS_PER_RUN."""
    if not left:
        return done
    limit = repos.scan_limit(started_at)
    if limit is not None:
        return max(done, min(limit, done + left))
    if done >= repos.OLD_SCANS_PER_RUN:
        return done
    return done + left if done + left <= repos.SCANS_PER_RUN else None


def judge(now: float, scan_jobs: list[dict], runs: list[dict] | None, listing: dict,
          died_started_at: float | None = None) -> dict | None:
    """How the last scan ended, None when Hermes has no scan run on record.
    `kind` is "finished", "failed" (with `failure`), "short" (it ended
    without an error but left repos it had to scan), "unsure" (it left some,
    and may have had to: how many it was to take isn't known), "ending" (a run of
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
    stopped = _stopped_early(counts) if counts else False
    kind = "failed" if failure else "unsure" if stopped is None else "short" if stopped else "finished"
    return {"kind": kind, "started_at": started_at, "ended_at": run["ended_at"], "failure": failure, "counts": counts}


def _stopped_early(counts: dict) -> bool | None:
    """Whether a run with these counts left repos it had to scan, None when
    that can't be told (_planned)."""
    if counts["planned"] is None:
        return True if counts["done"] < repos.SCANS_PER_RUN else None
    return counts["done"] < counts["planned"]


def _scanned(counts: dict) -> str:
    if counts["planned"] is None:
        return f"{counts['done']} {'repo' if counts['done'] == 1 else 'repos'} scanned, {counts['left']} still waiting"
    return f"{counts['done']} of {counts['planned']} {'repo' if counts['planned'] == 1 else 'repos'} scanned"


def message(outcome: dict, now: float) -> str:
    """The note's sentence for a scan that didn't end well, or may not have
    (`kind` failed, short, died or unsure)."""
    counts = outcome["counts"]
    if outcome["kind"] == "died":
        began = clock(outcome["started_at"], now)
        if counts and counts["planned"] != 0 and not _stopped_early(counts):
            # It got through its repos, or may have, and then went without a word.
            return f"The scan that started at {began} has no end on record · {_scanned(counts)}."
        scanned = f" · {_scanned(counts)}" if counts and counts["planned"] != 0 else ""
        return f"Scan stopped early{scanned} · it started at {began} and Hermes recorded no end for it."
    at = clock(outcome["ended_at"], now)
    if outcome["kind"] == "short":
        return f"Scan ended at {at} with {_scanned(counts)}. Hermes reported no error."
    if outcome["kind"] == "unsure":
        return (f"Scan ended at {at} · {_scanned(counts)}. Hermes reported no error, but it isn't known how many "
                "repos this scan was to take.")
    failure = outcome["failure"]
    if failure["usage"]:
        why = "Codex usage limit reached" if failure["codex"] else "the model's usage limit was reached"
        if failure["resets_at"] is not None:
            why += f", resets at {clock(failure['resets_at'], now)}"
    else:
        why = f"Hermes said: {failure['said'].rstrip('.')}"
    if counts is None:
        return f"Scan stopped early at {at} · {why}."
    if counts["planned"] == 0:
        return f"Scan failed at {at} · {why}."
    if not _stopped_early(counts):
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
