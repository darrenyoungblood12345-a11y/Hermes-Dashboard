"""Claude Code integration API — session reporting, bidirectional bridge."""

import json
import math
import sqlite3
import time
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, field_validator, model_validator

from app.config import DASHBOARD_DATA_DIR
from app.dashboard_db import get_dashboard_db_conn, get_dashboard_db_reader
from app.services.cost import total_sql


class ReportValidationRoute(APIRoute):
    """Keep nonfinite invalid inputs from breaking FastAPI's 422 response."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated_handler(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                detail = jsonable_encoder(exc.errors(), custom_encoder={
                    float: lambda value: value if math.isfinite(value) else str(value),
                })
                return JSONResponse(status_code=422, content={"detail": detail})

        return validated_handler


router = APIRouter(prefix="/api/claude", route_class=ReportValidationRoute)

DASHBOARD_DB = DASHBOARD_DATA_DIR / "dashboard.db"
SQLITE_MAX_INT = 9223372036854775807
# Event ids per preflight query: under SQLite's oldest bound-parameter limit (999).
PREFLIGHT_BATCH = 500
# How far ahead of this host's clock a reported event may be dated (the Mac's
# clock may run ahead). Such an event is stored as dated and counts once its
# time comes; one dated later is left out.
MAX_CLOCK_SKEW_SECONDS = 300


class UsageEvent(BaseModel):
    """A timestamped transcript event; the report owns its session identity."""
    event_id: str = Field(min_length=1, pattern=r"\S")
    timestamp: float = Field(gt=0, allow_inf_nan=False)
    role: Literal["user", "assistant", "usage"]
    is_subagent: int = Field(default=0, ge=0, le=1, strict=True)
    model: str | None = None
    input_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    output_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    cache_read_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    cache_creation_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    total_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)

    @field_validator("model", mode="before")
    @classmethod
    def model_name_or_none(cls, value):
        """A wrong-typed model costs the event its label, not its usage."""
        return value if isinstance(value, str) else None

    @model_validator(mode="after")
    def sqlite_safe_token_sum(self) -> "UsageEvent":
        if (self.input_tokens + self.output_tokens + self.cache_read_tokens
                + self.cache_creation_tokens) > SQLITE_MAX_INT:
            raise ValueError("event token component sum exceeds SQLite integer range")
        return self


class SessionReport(BaseModel):
    """Claude Code session data from a hook or transcript importer."""
    session_id: str
    repo: str = ""
    task: str = ""
    title: str = ""
    project_path: str = ""
    source_path: str = ""
    machine: str = ""
    model: str = "claude"
    turns: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    cost_usd: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    duration_ms: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    input_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    output_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    cache_read_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    cache_creation_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    total_tokens: int = Field(default=0, ge=0, le=SQLITE_MAX_INT)
    started_at: float | None = Field(default=None, allow_inf_nan=False)
    updated_at: float | None = Field(default=None, allow_inf_nan=False)
    events: list[UsageEvent] = Field(default_factory=list)
    # False when the reporter skipped unreadable lines or files: the events
    # it sends are stored, but only as a lower bound for the session.
    events_complete: bool = Field(default=False, strict=True)
    # The importer's session metadata as a JSON object; "" keeps the stored one.
    metadata_json: str = ""
    # Events left out for a date too far in the future.
    _future_events: int = PrivateAttr(default=0)
    # Events left out because they can't be stored: a bad field, or counts
    # past SQLite's INTEGER range (alone or merged with the stored ones).
    _invalid_events: int = PrivateAttr(default=0)

    @model_validator(mode="wrap")
    @classmethod
    def leave_out_invalid_events(cls, data, handler) -> "SessionReport":
        """One event that can't be stored costs only itself: rejecting the
        report lost the summary and every other event, on every Stop."""
        events = data.get("events") if isinstance(data, dict) else None
        if not isinstance(events, list):
            return handler(data)
        valid = []
        for event in events:
            try:
                valid.append(UsageEvent.model_validate(event))
            except ValidationError:
                continue
        report = handler({**data, "events": valid})
        report._invalid_events = len(events) - len(valid)
        return report

    @model_validator(mode="after")
    def sqlite_safe_token_sum(self) -> "SessionReport":
        if (self.input_tokens + self.output_tokens + self.cache_read_tokens
                + self.cache_creation_tokens) > SQLITE_MAX_INT:
            raise ValueError("session token component sum exceeds SQLite integer range")
        return self

    @model_validator(mode="after")
    def leave_out_future_events(self) -> "SessionReport":
        """Event times come from the reporter's clock. One ahead of this
        host's by more than the allowed skew (or a bad date) costs only those
        events, not the summary and every other event."""
        latest = time.time() + MAX_CLOCK_SKEW_SECONDS
        kept = [event for event in self.events if event.timestamp <= latest]
        self._future_events = len(self.events) - len(kept)
        self.events = kept
        return self

    @field_validator("metadata_json")
    @classmethod
    def metadata_is_a_json_object(cls, value: str) -> str:
        if not value:
            return value
        try:
            metadata = json.loads(value)
        except RecursionError as exc:
            # Pydantic turns only a ValueError (a decode error is one) into
            # a 422; JSON nested past the parser's depth was a 500.
            raise ValueError("metadata_json is nested too deeply") from exc
        if not isinstance(metadata, dict):
            raise ValueError("metadata_json must be a JSON object")
        return value

    def stored_metadata_json(self) -> str:
        """The metadata to store; partial events always flag the session's
        dated totals as a lower bound, even from a reporter that sends none."""
        if (self.events_complete or not self.events) and not (self._future_events or self._invalid_events):
            return self.metadata_json
        metadata = json.loads(self.metadata_json or "{}")
        metadata["period_attribution_incomplete"] = True
        return json.dumps(metadata)


def _merged_metadata_json(report: SessionReport, updated_at: float, stored: sqlite3.Row | None) -> str:
    """The session's metadata after `report`, which may arrive after a newer
    one (`stored`: the row's metadata_json and updated_at). The newer report's
    values win. The incomplete flag goes only when a newer complete report
    clears it: an older one hasn't read what the newer one couldn't."""
    text = report.stored_metadata_json()
    try:
        known = json.loads(stored["metadata_json"] or "{}") if stored else {}
    except (TypeError, ValueError, RecursionError):
        known = {}
    if not text or not known or not isinstance(known, dict):
        return text
    incoming = json.loads(text)
    flag = "period_attribution_incomplete"
    if updated_at < (stored["updated_at"] or 0):
        merged = {**incoming, **known}
        if incoming.get(flag):
            merged[flag] = True
    else:
        merged = {**known, **incoming}
        if report.events_complete and flag not in incoming:
            merged.pop(flag, None)
    return json.dumps(merged)


@router.post("/report")
def report_session(report: SessionReport):
    """Receive a Claude Code session report (called by Claude's Stop hook)."""
    now = time.time()
    started_at = report.started_at or now
    updated_at = report.updated_at or now
    project_path = report.project_path or report.repo
    repo = report.repo or project_path
    # A new row falls back to the session id as its title; on conflict that
    # placeholder (or an empty title) must not replace a real stored title.
    title = report.title or (report.task.splitlines()[0] if report.task else report.session_id)
    total_tokens = max(
        report.total_tokens,
        report.input_tokens + report.output_tokens
        + report.cache_read_tokens + report.cache_creation_tokens,
    )
    db = get_dashboard_db_conn()
    try:
        # Serialize preflight with writes; validate before changing any report data.
        db.execute("BEGIN IMMEDIATE")
        # The stored counts of the reported events, a batch of ids per query:
        # one SELECT per event took tens of thousands of queries per report.
        merged_components = {}
        event_ids = list(dict.fromkeys(event.event_id for event in report.events))
        for start in range(0, len(event_ids), PREFLIGHT_BATCH):
            batch = event_ids[start:start + PREFLIGHT_BATCH]
            placeholders = ", ".join("?" * len(batch))
            for event_id, *components in db.execute(
                f"""SELECT event_id, input_tokens, output_tokens, cache_read_tokens,
                           cache_creation_tokens FROM external_agent_events
                    WHERE agent='claude' AND session_id=? AND event_id IN ({placeholders})""",
                (report.session_id, *batch),
            ):
                merged_components[event_id] = tuple(components)
        storable = []
        for event in report.events:
            components = (
                event.input_tokens, event.output_tokens,
                event.cache_read_tokens, event.cache_creation_tokens,
            )
            merged = tuple(max(old, new) for old, new in zip(
                merged_components.get(event.event_id, (0, 0, 0, 0)), components,
            ))
            if sum(merged) > SQLITE_MAX_INT:
                # Merged with the stored counts its total leaves SQLite's
                # INTEGER range: left out, like an invalid event.
                report._invalid_events += 1
                continue
            merged_components[event.event_id] = merged
            storable.append(event)
        report.events = storable
        stored = db.execute(
            "SELECT metadata_json, updated_at FROM claude_sessions WHERE session_id=?", (report.session_id,)
        ).fetchone()
        db.execute(
            """INSERT INTO claude_sessions
               (session_id, source_path, machine, project_path, title, repo, task,
                model, turns, cost_usd, duration_ms, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens, total_tokens, started_at,
                updated_at, metadata_json, imported_at, reported_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                 source_path=COALESCE(NULLIF(excluded.source_path, ''), claude_sessions.source_path),
                 machine=COALESCE(NULLIF(excluded.machine, ''), claude_sessions.machine),
                 project_path=COALESCE(NULLIF(excluded.project_path, ''), claude_sessions.project_path),
                 title=COALESCE(NULLIF(NULLIF(excluded.title, ''), excluded.session_id), claude_sessions.title),
                 repo=COALESCE(NULLIF(excluded.repo, ''), claude_sessions.repo),
                 task=COALESCE(NULLIF(excluded.task, ''), claude_sessions.task),
                 model=COALESCE(NULLIF(excluded.model, ''), claude_sessions.model),
                 turns=MAX(COALESCE(claude_sessions.turns, 0), excluded.turns),
                 cost_usd=MAX(COALESCE(claude_sessions.cost_usd, 0), excluded.cost_usd),
                 duration_ms=MAX(COALESCE(claude_sessions.duration_ms, 0), excluded.duration_ms),
                 input_tokens=MAX(COALESCE(claude_sessions.input_tokens, 0), excluded.input_tokens),
                 output_tokens=MAX(COALESCE(claude_sessions.output_tokens, 0), excluded.output_tokens),
                 cache_read_tokens=MAX(COALESCE(claude_sessions.cache_read_tokens, 0), excluded.cache_read_tokens),
                 cache_creation_tokens=MAX(COALESCE(claude_sessions.cache_creation_tokens, 0), excluded.cache_creation_tokens),
                 total_tokens=MAX(COALESCE(claude_sessions.total_tokens, 0), excluded.total_tokens),
                 started_at=MIN(COALESCE(claude_sessions.started_at, excluded.started_at), excluded.started_at),
                 updated_at=MAX(COALESCE(claude_sessions.updated_at, 0), excluded.updated_at),
                 metadata_json=COALESCE(NULLIF(excluded.metadata_json, ''), claude_sessions.metadata_json),
                 reported_at=excluded.reported_at""",
            (
                report.session_id, report.source_path, report.machine, project_path,
                title, repo, report.task, report.model, report.turns, report.cost_usd,
                report.duration_ms, report.input_tokens, report.output_tokens,
                report.cache_read_tokens, report.cache_creation_tokens, total_tokens,
                started_at, updated_at, _merged_metadata_json(report, updated_at, stored), now, now,
            ),
        )
        # A Stop hook covers one parent session, not a complete import. Never
        # mark global import state or remove previously known events. Merges
        # only ever raise an event's counts, so partial event lists (skipped
        # unreadable lines, flagged above) are stored too.
        if report.events:
            db.executemany(
                """INSERT INTO external_agent_events
                   (agent, session_id, event_id, timestamp, role, is_subagent, model,
                    input_tokens, output_tokens, cache_read_tokens,
                    cache_creation_tokens, total_tokens)
                   VALUES ('claude', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(agent, session_id, event_id) DO UPDATE SET
                     timestamp=CASE
                       WHEN excluded.is_subagent < external_agent_events.is_subagent THEN excluded.timestamp
                       WHEN excluded.is_subagent > external_agent_events.is_subagent THEN external_agent_events.timestamp
                       ELSE MIN(external_agent_events.timestamp, excluded.timestamp) END,
                     is_subagent=MIN(external_agent_events.is_subagent, excluded.is_subagent),
                     model=COALESCE(NULLIF(excluded.model, ''), external_agent_events.model),
                     input_tokens=MAX(external_agent_events.input_tokens, excluded.input_tokens),
                     output_tokens=MAX(external_agent_events.output_tokens, excluded.output_tokens),
                     cache_read_tokens=MAX(external_agent_events.cache_read_tokens, excluded.cache_read_tokens),
                     cache_creation_tokens=MAX(external_agent_events.cache_creation_tokens, excluded.cache_creation_tokens),
                     total_tokens=MAX(
                       external_agent_events.total_tokens, excluded.total_tokens,
                       MAX(external_agent_events.input_tokens, excluded.input_tokens)
                       + MAX(external_agent_events.output_tokens, excluded.output_tokens)
                       + MAX(external_agent_events.cache_read_tokens, excluded.cache_read_tokens)
                       + MAX(external_agent_events.cache_creation_tokens, excluded.cache_creation_tokens)
                     )""",
                [
                    (
                        report.session_id, event.event_id, event.timestamp, event.role,
                        event.is_subagent, event.model, event.input_tokens,
                        event.output_tokens, event.cache_read_tokens,
                        event.cache_creation_tokens,
                        max(event.total_tokens, event.input_tokens + event.output_tokens
                            + event.cache_read_tokens + event.cache_creation_tokens),
                    )
                    for event in report.events
                ],
            )
        db.commit()
        return {"ok": True, "session_id": report.session_id,
                "future_events_left_out": report._future_events,
                "invalid_events_left_out": report._invalid_events}
    finally:
        db.close()


@router.get("/sessions")
def get_sessions(limit: int = 20):
    """Get recent Claude Code sessions."""
    db = get_dashboard_db_reader()
    try:
        rows = db.execute(
            "SELECT * FROM claude_sessions ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return {"sessions": [dict(r) for r in rows]}
    finally:
        db.close()


@router.get("/stats")
def get_stats():
    """Aggregated Claude Code usage stats."""
    db = get_dashboard_db_reader()
    try:
        row = db.execute(
            f"""SELECT
                COUNT(*) as total_sessions,
                COALESCE(SUM(cost_usd), 0) as total_cost,
                {total_sql("input_tokens")} as total_input_tokens,
                {total_sql("output_tokens")} as total_output_tokens
            FROM claude_sessions"""
        ).fetchone()
        return {
            "total_sessions": row[0],
            "total_cost": round(row[1], 4),
            "total_input_tokens": int(row[2]),
            "total_output_tokens": int(row[3]),
        }
    finally:
        db.close()


@router.post("/delegate")
def delegate_to_claude(request: Request):
    """Hermes delegates a coding task to Claude Code on another machine.
    
    Body: {"task": "Fix the auth bug in src/auth.py", "repo": "~/project"}
    Returns: {"ok": true, "session_id": "...", "output": "..."}
    """
    # This is a stub for now — requires async handling
    return {
        "ok": False,
        "error": "Delegation not yet implemented. Use the Hermes→Claude SSH bridge directly.",
    }
