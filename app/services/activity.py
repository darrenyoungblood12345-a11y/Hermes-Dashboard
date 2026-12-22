"""Unified activity timeline across sessions, cron runs, and file changes.

Events are ordered by epoch time (local ISO strings sort wrongly across a DST
change) and paged with a "<epoch>|<id>" cursor: a bare second-resolution
timestamp dropped every other event sharing that second at a page boundary.

In the All feed, a script job's runs of one day are one row ("Cron run — RTX
4080 Kryptex Watchdog ×29"): a 15-minute watchdog and the hourly importers
filled 45 of its first 50 rows. The Cron feed lists every run.
"""
import logging
import re
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from app import agents
from app.agent_context import Agent, agent_scope, current_agent, path_for
from app.config import CRON_OUTPUT_DIR, MEMORIES_DIR, PROJECTS_DIR
from app.db import (
    NON_CHAT_SOURCES,
    StateDbUnavailable,
    delegated_session_sql,
    query_state_db,
    state_db_columns,
    visible_sessions_sql,
)
from app.services import projects, skills
from app.services.sessions import continuation_segment_sql, session_surface
from app.services.tasks import cron_run_job, cron_run_sql, load_cron_jobs, load_current_cron_jobs

logger = logging.getLogger(__name__)

# Shown in the feed's tag column (.feed-tag): five letters at most.
TYPE_LABELS = {
    "conversation": "CHAT",
    "cron_run": "CRON",
    "background": "AGENT",
    "memory_change": "MEM",
    "skill_change": "SKILL",
    "project_change": "PROJ",
}

# Cron runs and subagents are state.db sessions too, but not conversations.
SESSION_TYPES = ("conversation", "cron_run", "background")
# Hermes named a cron run's session cron_<job id>_<start as YYYYMMDD_HHMMSS>
# until the gateway ran cron; since, its admission names the job (cron_run_sql).
CRON_SESSION_ID_RE = re.compile(r"^cron_([0-9a-f]{8,16})_")
# How long before its output file was written a cron run may have started:
# three days, for one that runs longer than a day.
CRON_RUN_MAX_SECONDS = 3 * 86_400


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _event(epoch: float, **fields) -> dict:
    return {"epoch": float(epoch), "ts": _iso(epoch), **fields}


def _id_prefix() -> str:
    """What starts the id of every event of the agent being read: nothing
    for the local agent (its ids are as they always were, so a cursor from
    before still pages), "<agent id>:" for a mirror. The feed's order and its
    paging cursor are (time, id): with the prefix two agents' events never
    share an id, and the order is one order across them."""
    agent = current_agent()
    return f"{agent.id}:" if agent.is_mirror else ""


def _with_mtimes(paths: Iterable[Path]) -> list[tuple[float, Path]]:
    """(mtime, path) for each path that can still be stat'ed. A dangling
    symlink, or a file Hermes moves or deletes between the glob and the stat
    (hub sync and the curator rewrite skills in place), is skipped: these
    sources are read on every request, so one unreadable file must never
    fail the whole feed."""
    stamped = []
    for path in paths:
        try:
            stamped.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return stamped


def _session_events(
    limit: int, position: tuple[float, str] | None = None, types: set[str] | None = None,
) -> list[dict]:
    """State.db sessions as events, the newest `limit` of them before the
    paging cursor `position`. Raises sqlite3.Error when state.db is there but
    can't be read (get_activity reports that)."""
    session_types = [t for t in SESSION_TYPES if types is None or t in types]
    if not session_types:
        return []
    try:
        rows = _session_rows(limit, position, session_types)
    except StateDbUnavailable:
        return []  # still show cron runs and file changes
    return [_session_event(r) for r in rows]


def _session_event(row: dict) -> dict:
    # Named as in the session list: the gateway stores every local chat as
    # "local", with the surface that started it in created_source.
    surface = session_surface(row["source"], row.get("created_source"))
    fields = {
        "id": f"{_id_prefix()}session-{row['id']}",
        "type": row["type"],
        "source": row["source"],
        "title": row["title"][:90],
        "detail": f"{surface} · {row['message_count']} messages · {row['model'] or 'unknown model'}",
    }
    if row["type"] == "cron_run":
        # _name_cron_runs swaps in the job's name when the CLI knows it.
        fields.update(title=f"Cron run — {row['title']}"[:90], job_id=_cron_job_id(row) or None)
    return _event(row["started_at"], **fields)


def _cron_job_id(row: dict) -> str:
    """The job a cron run's session row is of, "" when nothing names it."""
    job = CRON_SESSION_ID_RE.match(row["id"])
    return job.group(1) if job else cron_run_job(row.get("cron_request_id"), row.get("cron_policy_job"))


def _session_type_sql() -> str:
    """A session's feed type. A subagent's session is source 'subagent', or
    keeps its parent's source ("desktop" for one of a desktop chat, "cron"
    for one of a cron run) with Hermes's _delegate_from marker: background
    work either way, not a conversation or a run of its own. So are Hermes's
    other non-chat sessions (kanban workers, curator, batch and tool runs,
    one-shot `chat -q` runs: db.NON_CHAT_SOURCES)."""
    background = ", ".join(f"'{source}'" for source in NON_CHAT_SOURCES if source != "cron")
    return (
        f"CASE WHEN source IN ({background}) OR {delegated_session_sql()} THEN 'background'"
        " WHEN source = 'cron' THEN 'cron_run' ELSE 'conversation' END"
    )


def _session_rows(limit: int, position: tuple[float, str] | None, session_types: list[str]) -> list[dict]:
    # The whole cursor, time and event id, applies before LIMIT, in the
    # feed's own order (time, then id). With the time alone (`<=`), more
    # sessions sharing the cursor's time than the cap filled it with rows
    # already shown, and paging skipped the rest and everything older.
    # The type filter runs before LIMIT too: filtering afterwards let a burst
    # of cron sessions fill the cap and end Conversations paging early.
    before, before_id = position or (float("inf"), "")
    placeholders = ", ".join("?" * len(session_types))
    created = "created_source" if "created_source" in state_db_columns("sessions") else "NULL AS created_source"
    session_type = _session_type_sql()
    return query_state_db(
        f"""
        SELECT id, source, {created}, started_at, COALESCE(title, display_name, 'Untitled session') AS title,
               message_count, model, {session_type} AS type, {cron_run_sql()}
        FROM sessions
        WHERE started_at <= ? AND NOT (started_at = ? AND ? || 'session-' || id >= ?)
          AND {visible_sessions_sql()} AND {session_type} IN ({placeholders})
          -- A compression segment is its chat's, listed once, when it began.
          AND NOT {continuation_segment_sql()}
        ORDER BY started_at DESC, id DESC
        LIMIT ?
        """,
        (before, before, _id_prefix(), before_id, *session_types, limit),
    )


def _cron_session_starts(since: float) -> dict[str, list[float]]:
    """When each job's sessions started, from `since` on: all of those the
    feed lists as cron runs (_session_rows' filters), on whichever page. From
    the page's own sessions, a run with more sessions started after it than a
    page holds was listed twice. {} when state.db can't be read."""
    try:
        rows = query_state_db(
            f"""
            SELECT id, started_at, {cron_run_sql()} FROM sessions
            WHERE started_at >= ? AND {visible_sessions_sql()} AND {_session_type_sql()} = 'cron_run'
              AND NOT {continuation_segment_sql()}
            ORDER BY started_at
            """,
            (since,),
        )
    except StateDbUnavailable:
        return {}
    except sqlite3.Error as e:
        logger.warning("Couldn't read the cron runs' sessions from state.db: %s: %s", type(e).__name__, e)
        return {}
    starts = defaultdict(list)
    for row in rows:
        starts[_cron_job_id(row)].append(row["started_at"])
    return starts


def _cron_events(
    limit: int, position: tuple[float, str] | None = None,
    match_sessions: bool = True, by_day: bool = False,
) -> list[dict]:
    """One event per run output, except runs already listed as their session:
    the newest `limit` of them before the paging cursor `position`. With
    `by_day`, a job's outputs of one (local) day are one event (_day_rows).

    An agent job's run is also a cron session, and its output file is written
    when the run ends: an output is that session's run when the job started a
    session since its previous output. Script-only jobs have no sessions.
    Without `match_sessions` every output is an event.
    """
    try:
        job_dirs = [path for path in path_for(CRON_OUTPUT_DIR, "cron", "output").iterdir() if path.is_dir()]
    except FileNotFoundError:
        return []  # no cron runs yet
    except OSError as e:
        # Unreadable, or replaced mid-scan: still show sessions and file changes.
        logger.warning("Couldn't list cron run outputs: %s", e)
        return []
    files = {job_dir.name: sorted((mtime, f.name) for mtime, f in _with_mtimes(job_dir.glob("*.md")))
             for job_dir in job_dirs}
    oldest = min((stamped[0][0] for stamped in files.values() if stamped), default=None)
    session_starts = {}
    if match_sessions and oldest is not None:
        session_starts = _cron_session_starts(oldest - CRON_RUN_MAX_SECONDS)
    prefix = _id_prefix()
    outputs = []
    for job_id, stamped in files.items():
        starts = session_starts.get(job_id, [])
        previous = float("-inf")
        for mtime, filename in stamped:
            has_session = bisect_right(starts, mtime) > bisect_right(starts, previous)
            previous = mtime
            if not has_session:
                outputs.append((mtime, f"{prefix}cron-{job_id}-{filename}", job_id, filename))
    rows = _day_rows(outputs) if by_day else [(*output, 1, output[3]) for output in outputs]
    # The whole cursor, before the cap and in the feed's order (time, then
    # id), as for sessions (_session_rows). A day's row is placed by its
    # latest run and made from all of that day's, whatever the cursor, so a
    # page boundary within the day never lists its earlier runs again.
    rows = sorted((row for row in rows if position is None or row[:2] < position), reverse=True)
    return [
        _event(
            mtime,
            id=event_id,
            type="cron_run",
            source="cron",
            job_id=job_id,
            runs=runs,
            title=f"Cron run — job {job_id[:12]}" + (f" ×{runs}" if runs > 1 else ""),
            detail=detail,
        )
        for mtime, event_id, job_id, _filename, runs, detail in rows[:limit]
    ]


def _day_rows(outputs: list[tuple[float, str, str, str]]) -> list[tuple]:
    """(time, id, job, file, runs, detail) per job and local day of
    `outputs`: a day with one run is that run's row as the Cron feed has it;
    one with more is one row at its latest run, saying how many and when."""
    days = defaultdict(list)
    for output in outputs:
        days[(output[2], datetime.fromtimestamp(output[0]).date())].append(output)
    rows = []
    for (job_id, day), runs in days.items():
        runs.sort()
        if len(runs) == 1:
            rows.append((*runs[0], 1, runs[0][3]))
            continue
        first, last = (datetime.fromtimestamp(run[0]).strftime("%H:%M") for run in (runs[0], runs[-1]))
        detail = f"{len(runs)} runs, {first}–{last} · latest {runs[-1][3]}"  # the row's time has the day
        rows.append((runs[-1][0], f"{_id_prefix()}cron-{job_id}-day-{day.isoformat()}", job_id, runs[-1][3],
                     len(runs), detail))
    return rows


def _cron_job_names(job_ids: set[str]) -> dict[str, str]:
    """Job id → name from `hermes cron list`, for the jobs of a page's cron
    rows. {} when the CLI fails, so cron rows keep their fallback title.

    The Tasks card's cached list (load_cron_jobs) serves at once and is
    refreshed in the background (~2 s CLI). But one that sat cached through a
    quiet spell is from before any job Hermes made since: its runs were
    titled by id until the names, cached 5 min on top, caught up. When that
    outdated list doesn't name a job on the page, the CLI is asked first."""
    jobs, _error = load_cron_jobs()
    names = {job["id"]: job["name"] for job in jobs if job["name"]}
    if job_ids - names.keys() and any(job.get("outdated") for job in jobs):
        jobs, _error = load_current_cron_jobs()
        names = {job["id"]: job["name"] for job in jobs if job["name"]}
    return names


def _name_cron_runs(events: list[dict]) -> None:
    job_ids = {event["job_id"] for event in events if event.get("job_id")}
    if not job_ids:
        return  # don't run the CLI for a page without cron rows
    names = _cron_job_names(job_ids)
    for event in events:
        name = names.get(event.get("job_id"))
        if name:
            runs = event.get("runs") or 1
            event["title"] = f"Cron run — {name}" + (f" ×{runs}" if runs > 1 else "")


def _file_change_events() -> list[dict]:
    events = []
    memories = path_for(MEMORIES_DIR, "memories")
    for name, path in (("Agent memory", memories / "MEMORY.md"), ("User profile", memories / "USER.md")):
        try:
            mtime, chars = path.stat().st_mtime, len(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue  # absent, or moved or unreadable mid-scan
        events.append(_event(
            mtime,
            id=f"{_id_prefix()}memory-{path.name}",
            type="memory_change",
            source="memory",
            title=f"{name} updated",
            detail=f"{chars:,} chars",
        ))
    # The newest couple of the skills the Skills card lists (top-level and
    # nested ones included); enumerating all of them as "changes" is noise.
    try:
        skill_files = skills.skill_files()
    except OSError as e:
        # An unreadable skills folder: still show the other changes.
        logger.warning("Couldn't list skills: %s", e)
        skill_files = []
    for mtime, skill_md in sorted(_with_mtimes(skill_files), reverse=True)[:2]:
        rel = skill_md.relative_to(skills.skills_dir())
        events.append(_event(
            mtime,
            # The path, not the slug: devops/dup and writing/dup are two
            # skills, and the paging cursor tells events apart by id.
            id=f"{_id_prefix()}skill-{rel.parent.as_posix()}",
            type="skill_change",
            source="skills",
            title=f"Skill updated: {skill_md.parent.name}",
            detail=skills.skill_category(rel),
        ))
    # Projects are the dashboard's own, kept beside the local agent only.
    if not current_agent().is_mirror and PROJECTS_DIR.is_dir():
        for mtime, project_md in _with_mtimes(PROJECTS_DIR.glob("*.md")):
            events.append(_event(
                mtime,
                id=f"project-{project_md.stem}",
                type="project_change",
                source="projects",
                title=f"Project updated: {_project_name(project_md)}",
                detail="",
            ))
    return events


def _project_deletion_events() -> list[dict]:
    """Projects deleted in the dashboard (projects.deleted_projects). The
    "Project updated" rows come from files that still exist, so a delete left
    no trace in Changes. A delete says where its file is kept, to restore it
    from (none for a delete from before files were kept). The local agent's
    only: projects are the dashboard's own, kept beside it."""
    if current_agent().is_mirror:
        return []
    return [
        _event(
            record["ts"],
            # Per delete: a slug can be deleted, made again and deleted again.
            id=f"deleted-project-{record['slug']}-{record['ts']!r}",
            type="project_change",
            source="projects",
            title=f"Project deleted: {record['name']}",
            detail=f"{record['slug']}.md"
                   + (f", kept as {projects.DELETED_DIR_NAME}/{record['file']}" if record["file"] else ""),
        )
        for record in projects.deleted_projects()
    ]


def _project_name(project_md: Path) -> str:
    """The name the Projects card shows, or the slug when the file can't be read."""
    try:
        return str(projects.load_project_file(project_md).get("name") or project_md.stem)
    except (OSError, ValueError):
        return project_md.stem  # moved mid-scan, or malformed frontmatter


def _parse_cursor(cursor: str | None) -> tuple[float, str] | None:
    epoch, sep, event_id = (cursor or "").partition("|")
    try:
        return (float(epoch), event_id) if sep else None
    except ValueError:
        return None


def _sort_key(event: dict) -> tuple[float, str]:
    return (event["epoch"], event["id"])


def _mirror_events(agent: Agent, position: tuple[float, str] | None, wanted: set[str] | None) -> list[dict]:
    """A mirror agent's events, from its copy, tagged with the agent. What
    can't be read of the copy is left out: the local agent's feed still shows."""
    try:
        with agent_scope(agent):
            events, _sessions_error = _agent_events(position, wanted)
    except (sqlite3.Error, OSError) as error:
        logger.warning("Couldn't read %s's synced activity: %s: %s", agent.label, type(error).__name__, error)
        return []
    for event in events:
        event["agent_tag"], event["agent_id"] = agent.tag, agent.id
    return events


def get_activity(cursor: str | None = None, types: list[str] | None = None, limit: int = 50) -> dict:
    """A page of the feed. With mirror agents set up (app/agents.py) theirs
    are in it too, each event tagged with its agent: every agent applies the
    cursor and its own caps, and the page is the newest of them all, so
    nothing is skipped between pages."""
    position = _parse_cursor(cursor)
    wanted = set(types) if types else None
    events, sessions_error = _agent_events(position, wanted)
    mirrors = agents.mirror_agents()
    if mirrors:
        local_tag = agents.local_agent().tag
        for event in events:
            event["agent_tag"] = local_tag
        for agent in mirrors:
            events += _mirror_events(agent, position, wanted)
    if wanted:
        events = [e for e in events if e["type"] in wanted]
    if position:
        events = [e for e in events if _sort_key(e) < position]
    events.sort(key=_sort_key, reverse=True)
    page = events[:limit]
    # A cron run is named after its job by its own agent's list of jobs.
    _name_cron_runs([event for event in page if not event.get("agent_id")])
    for agent in mirrors:
        with agent_scope(agent):
            _name_cron_runs([event for event in page if event.get("agent_id") == agent.id])
    for event in page:
        event["icon"] = TYPE_LABELS.get(event["type"], "•")
    last = page[-1] if page else None
    return {
        "items": page,
        "next_cursor": f"{last['epoch']!r}|{last['id']}" if last and len(events) > limit else None,
        # Only for the feeds that list conversations (All, Conversations): the
        # Cron feed lists every run from its output file without the sessions.
        "sessions_error": sessions_error if wanted is None or "conversation" in wanted else None,
    }


def _agent_events(position: tuple[float, str] | None, wanted: set[str] | None) -> tuple[list[dict], str | None]:
    """The events of the agent being read that a page may hold, unsorted, and
    why its sessions couldn't be read (None when they could)."""
    # Each source applies the whole cursor before its own cap, so paging can
    # reach events older than the first 150 sessions / 100 cron runs, and a
    # group sharing one time bigger than a cap is paged through, not skipped.
    try:
        sessions, sessions_error = _session_events(limit=150, position=position, types=wanted), None
    except sqlite3.Error as e:
        # There but unreadable (malformed, no permission, a lasting lock):
        # leave sessions out and keep the rest. As the Tasks card's Running
        # section does, the feed says why, where conversations would be:
        # "Nothing here yet." read as if there had been none.
        logger.warning("Couldn't read sessions for Activity from state.db: %s: %s", type(e).__name__, e)
        sessions, sessions_error = [], str(e)[:200]
    # The All feed has a script job's runs of a day as one row; the Cron feed
    # lists each.
    cron_runs = _cron_events(
        limit=100, position=position, by_day=wanted is None,
        # Not for a feed that drops the cron runs, nor again from a state.db
        # that just couldn't be read.
        match_sessions=sessions_error is None and (wanted is None or "cron_run" in wanted),
    )
    return sessions + cron_runs + _file_change_events() + _project_deletion_events(), sessions_error
