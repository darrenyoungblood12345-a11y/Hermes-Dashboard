"""Cost & usage aggregation.

Two sources, shown side by side because they measure different things:
- state.db usage — what Hermes itself tracked (estimates, and only since cost
  tracking began ~2026-04-17), per billing route as `hermes insights` counts it.
- OpenRouter API (/credits, /key) — authoritative account/key-level spend,
  including usage outside Hermes and before tracking began.
"""
import contextlib
import contextvars
import ipaddress
import json
import logging
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from app import agents
from app.agent_context import Agent, agent_scope
from app.cache import ttl_cache
from app.colors import pct_color
from app.config import DASHBOARD_DATA_DIR, HERMES_HOME
from app.dashboard_db import connect_read_only

DASHBOARD_DB = DASHBOARD_DATA_DIR / "dashboard.db"
from app.db import StateDbUnavailable, query_state_db, read_state_db, state_db_columns, visible_sessions_sql
from app.services import agent_sync
from app.services.claude_titles import shown_title
from app.services.model_prices import PRICE_FIELDS, list_price, list_value, model_prices
from app.services.platforms import env_value
from app.services.sessions_stats import humanize_ago

PERIOD_SECONDS = {
    "day": 86_400,
    "week": 7 * 86_400,
    "month": 30 * 86_400,
    "year": 365 * 86_400,
    "all": None,
}
# What the Hermes-tracked figures of a period are. state.db has no dated
# per-call usage (session_model_usage keeps running totals per session), so,
# as in `hermes insights`, a period counts the sessions that started in it
# with all their usage, and none of a session started before it.
PERIOD_WINDOW = {
    "day": "today",
    "week": "in the last 7 days",
    "month": "in the last 30 days",
    "year": "in the last 365 days",
    # Nothing starts before it: no session is left out.
    "all": None,
}
PERIOD_SESSIONS_LABEL = {
    period: f"sessions started {window}" if window else "all sessions"
    for period, window in PERIOD_WINDOW.items()
}
# The visible sessions started before a period that Hermes recorded a model
# call for in it (session_model_usage.last_seen): the period's figures leave
# all of their usage out. Each session's usage rows are read by the table's
# primary key, which starts with session_id.
EARLIER_SESSIONS_SQL = """
    SELECT COUNT(*) AS n FROM sessions s
    WHERE s.started_at < ? AND {shown} AND EXISTS (
        SELECT 1 FROM session_model_usage u WHERE u.session_id = s.id AND u.last_seen >= ?
    )
"""

CLAUDE_PRO_STUB_PATH = DASHBOARD_DATA_DIR / "claude_pro_usage.json"
ENV_PATH = HERMES_HOME / ".env"

# /key reports calendar UTC periods (the current UTC day, the UTC week from
# Monday, the UTC month), not the windows the Hermes-tracked figures use (Day
# since local midnight, then rolling 7/30/365 days); year has no API
# equivalent, so year and all both fall back to lifetime usage.
OPENROUTER_PERIOD_FIELD = {
    "day": "usage_daily",
    "week": "usage_weekly",
    "month": "usage_monthly",
    "year": "usage",
    "all": "usage",
}
# The window each /key figure really covers, shown next to it so "$0.00 this
# UTC week" isn't read as the same window as the rolling Hermes "week".
OPENROUTER_PERIOD_LABEL = {
    "day": "this UTC day",
    "week": "this UTC week",
    "month": "this UTC month",
    "year": "lifetime",
    "all": "lifetime",
}

logger = logging.getLogger(__name__)

# What _local_usage has read for the answer being made (one_reading), by period.
_answer_usage: contextvars.ContextVar[dict | None] = contextvars.ContextVar("cost_answer_usage", default=None)

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
COST_KEYS = ("estimated_cost_usd", "actual_cost_usd")
# What session_model_usage must have for its rows to be used at all. Its other
# columns are read as NULL (not recorded) where an older Hermes lacks them.
ROUTE_CORE_COLUMNS = frozenset({"session_id", "model", "billing_provider", *TOKEN_KEYS})
# Hermes' billing mode for a subscription route (OpenAI Codex / ChatGPT): no
# provider invoice, so `hermes insights` counts those sessions as "Included".
SUBSCRIPTION_INCLUDED = "subscription_included"
# The providers a subscription pays for. Hermes also gives a Codex session's
# fallback calls (OpenRouter, on the first install) the session's subscription mode.
SUBSCRIPTION_PROVIDERS = frozenset({"openai-codex"})
# The Claude and Codex importers run hourly: a full import older than this
# means they have been failing (or the Mac was asleep or offline).
STALE_IMPORT_SECONDS = 2 * 3600
# Every run tries every Mac the importer is set up for: a machine it has not
# tried for a day is no longer one of them (renamed, or left out of --hosts).
RETIRED_MACHINE_SECONDS = 86400
# The "By model" rows the card lists; the rest are summed into one line (All
# has twenty models, most of them a title generation or two).
MODEL_ROWS = 8
# The models a mirror agent's own card lists.
AGENT_CARD_MODELS = 4
# What a model served from the agent's own machine is called, in place of
# its provider (Hermes files a llama-server or LM Studio as "custom").
LOCAL_MODEL_LABEL = "Local model"


# The metadata of an external agent's sessions active in a period: last
# active in it, or with events in it. The events are one list for the query
# (IN), read once from the (agent, timestamp) index. As a correlated EXISTS,
# SQLite searched that index's whole period once per session not updated in
# it, rather than the session's own rows: Month, with most sessions older and
# a wide window, took 2.3 s of the Cost card's 2.9 s on a home server's store.
PERIOD_SESSIONS_METADATA_SQL = """
    SELECT s.metadata_json FROM {table} s
    WHERE COALESCE(s.updated_at, s.started_at) >= ? OR s.session_id IN (
        SELECT e.session_id FROM external_agent_events e
        WHERE e.agent=? AND e.timestamp>=? AND e.timestamp<?
    )
"""


def total_sql(count: str) -> str:
    """SQL for the sum of a column of counts that never fails. SUM raises
    "integer overflow" past SQLite's INTEGER range, which a few of the largest
    counts a report may hold reach. Summed as two halves, a total in range is
    the same integer, and one past it a float."""
    return f"COALESCE(SUM(({count}) >> 32) * 4294967296 + SUM(({count}) & 4294967295), 0)"


# An external agent's usage in a period, by the time of each message.
PERIOD_USAGE_SQL = f"""
    SELECT COUNT(DISTINCT session_id) AS sessions,
           COALESCE(SUM(CASE WHEN role IN ('user','assistant') THEN 1 ELSE 0 END),0) AS messages,
           COALESCE(SUM(CASE WHEN role IN ('user','assistant')
               AND is_subagent=0 THEN 1 ELSE 0 END),0) AS main_messages,
           COALESCE(SUM(CASE WHEN role IN ('user','assistant')
               AND is_subagent=1 THEN 1 ELSE 0 END),0) AS subagent_messages,
           {total_sql("total_tokens")} AS tokens,
           {total_sql("CASE WHEN is_subagent=0 THEN total_tokens ELSE 0 END")} AS main_tokens,
           {total_sql("CASE WHEN is_subagent=1 THEN total_tokens ELSE 0 END")} AS subagent_tokens
    FROM external_agent_events
    WHERE agent=? AND timestamp>=? AND timestamp<?
"""
# And, where the Codex importer keeps it, a session with a thread still owed
# a complete read that was active in the period: a child counted with an
# older root (folded) adds no event and no time of its own to the root's row.
# A store without the column (an importer from before it) is read as before.
PERIOD_PENDING_READS_SQL = """    OR s.attribution_activity_at >= ?
"""


def _period_cutoff(period: str) -> float:
    if period == "day":
        # DAY means today on the dashboard host, not the previous 24 hours.
        return datetime.fromtimestamp(time.time()).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
    seconds = PERIOD_SECONDS.get(period, 86_400)
    return 0.0 if seconds is None else time.time() - seconds


def _openrouter_key() -> str | None:
    """OPENROUTER_API_KEY from ~/.hermes/.env, read by the .env parser the
    Repos tab's token uses (`export KEY=…`, quoted values, trailing
    comments). Its own copy sent `"sk-or-…" # note` with a quote on (401)."""
    return env_value("OPENROUTER_API_KEY", ENV_PATH) or None


@ttl_cache(60)
def get_openrouter_account() -> dict | None:
    """Live account + key usage from the OpenRouter API. None on any failure
    (offline, key missing) — callers fall back to Hermes-tracked data."""
    key = _openrouter_key()
    if not key:
        return None
    headers = {"Authorization": f"Bearer {key}"}
    try:
        credits = httpx.get(
            "https://openrouter.ai/api/v1/credits", headers=headers, timeout=5
        ).json()["data"]
        key_info = httpx.get(
            "https://openrouter.ai/api/v1/key", headers=headers, timeout=5
        ).json()["data"]
    except Exception:
        return None
    total_credits = credits.get("total_credits") or 0
    total_usage = credits.get("total_usage") or 0
    return {
        "total_credits": total_credits,
        "total_usage": total_usage,
        "remaining": max(0.0, total_credits - total_usage),
        "credits_color": pct_color(total_usage, total_credits),
        "key_usage": {
            period: key_info.get(field) or 0.0
            for period, field in OPENROUTER_PERIOD_FIELD.items()
        },
    }


def _read_usage(conn: sqlite3.Connection, cutoff: float) -> tuple[list[dict], list[dict]]:
    """The sessions started since `cutoff` and their session_model_usage rows,
    all read on `conn`, in its one read transaction: with a connection each, a
    session hidden or a mirror's copy replaced in between left sessions of
    one state.db with the routes of another."""
    def columns_of(table: str) -> set[str]:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}

    def or_null(prefix: str, names: tuple[str, ...], columns: set[str]) -> str:
        return ", ".join(f"{prefix}{name}" if name in columns else f"NULL AS {name}" for name in names)

    columns = columns_of("sessions")
    # Where the route's calls went: a model on the agent's own machine has a
    # loopback address in billing_base_url (_is_local_route).
    optional = or_null("s.", ("billing_mode", "model", "billing_base_url"), columns)
    # Like Stats, the sessions Hermes hides aren't counted
    # (db.visible_sessions_sql, which reads on a connection of its own).
    shown = "COALESCE(s.hidden, 0) = 0" if "hidden" in columns else "1"
    sessions = [dict(row) for row in conn.execute(
        f"SELECT id, message_count, billing_provider, {optional}, "
        f"{', '.join(TOKEN_KEYS + COST_KEYS)} "
        f"FROM sessions s WHERE started_at >= ? AND {shown}",
        (cutoff,),
    )]
    usage_columns = columns_of("session_model_usage")
    if not ROUTE_CORE_COLUMNS <= usage_columns:
        return sessions, []
    optional = or_null("u.", ("billing_mode", "billing_base_url", "task", *COST_KEYS), usage_columns)
    routes = [dict(row) for row in conn.execute(
        f"SELECT u.session_id, u.model, u.billing_provider, {optional}, "
        + ", ".join(f"u.{key}" for key in TOKEN_KEYS)
        + " FROM session_model_usage u JOIN sessions s ON s.id = u.session_id"
        f" WHERE s.started_at >= ? AND {shown}",
        (cutoff,),
    )]
    return sessions, routes


def _beyond(session: dict, routes: list[dict], key: str) -> float:
    """What the session's row counts under `key` beyond `routes`. Rounded so
    float noise between the two sums isn't a route of its own."""
    return round(max(0, (session[key] or 0) - sum(route[key] or 0 for route in routes)), 9)


def _share_actual(actual: float, routes: list[dict]) -> bool:
    """Gives what a session was billed beyond its routes' billed figures
    (`actual`) to those of `routes` that have none, in proportion to their
    estimates: it is the bill for the usage they estimate, so a route of its
    own for it counted that usage twice. False when no route can take it. A
    route's billed figure of 0 is one Hermes didn't record (the column's
    default)."""
    takers = [route for route in routes
              if not route["actual_cost_usd"] and (route["estimated_cost_usd"] or 0) > 0]
    if not actual or not takers:
        return False
    estimated = sum(route["estimated_cost_usd"] for route in takers)
    for route in takers:
        route["actual_cost_usd"] = actual * (route["estimated_cost_usd"] / estimated)
    return True


@ttl_cache(10)
def _usage_by_route(period: str) -> tuple[list[dict], list[dict]]:
    """The period's sessions, and their usage split by billing route.

    The sessions row keeps a session's first route and only its main-loop
    counters, while Hermes files every API call in session_model_usage under
    the route that served it, auxiliary work (title generation, compression,
    vision) included. Summing the sessions rows missed the auxiliary usage and
    filed a fallback model's usage under the session's first provider (a Codex
    session's DeepSeek fallback counted as Codex spend). As `hermes insights`
    does, the counters a session has beyond its per-route rows (sessions from
    before the table, cumulative gateway updates) stay with its own route. A
    billed figure only the session has is shared by the usage it is for
    (_share_actual): the main loop's, on its routes or beyond them, and never
    auxiliary work, which the sessions row leaves out.
    """
    sessions, recorded_routes = read_state_db(lambda conn: _read_usage(conn, _period_cutoff(period)))
    routes_by_session = defaultdict(list)
    for route in recorded_routes:
        routes_by_session[route["session_id"]].append(route)
    routes = []
    for session in sessions:
        recorded = routes_by_session[session["id"]]
        routes.extend(recorded)
        rest = {key: _beyond(session, recorded, key) for key in TOKEN_KEYS + COST_KEYS}
        # What no route has of the main loop's usage takes its part of the bill
        # too, by its own estimate: an older session's whole bill went to the
        # one fallback Hermes had filed a route for. The bill is the main
        # loop's alone, so nothing billed for auxiliary work comes off it.
        main_loop = [route for route in recorded if not route["task"]]
        rest["actual_cost_usd"] = _beyond(session, main_loop, "actual_cost_usd")
        left = {"estimated_cost_usd": _beyond(session, main_loop, "estimated_cost_usd"), "actual_cost_usd": 0}
        billed = _share_actual(rest["actual_cost_usd"], [*main_loop, left])
        if billed:
            rest.update(left)
        if any(rest.values()):
            routes.append({
                "session_id": session["id"],
                "model": session["model"],
                "billing_provider": session["billing_provider"],
                "billing_mode": session["billing_mode"],
                "billing_base_url": session["billing_base_url"],
                **rest,
                # The bill covers this usage too: with no estimate to share
                # it by, its cost of 0 is neither "none recorded" nor a
                # subscription's.
                "billed": billed,
            })
    return sessions, routes


@contextlib.contextmanager
def one_reading():
    """What is asked for inside counts one reading of the local agent's
    state.db: _usage_by_route's 10 s could run out between the provider cards
    and the headline of one answer, which then counted different usage."""
    token = _answer_usage.set({})
    try:
        yield
    finally:
        _answer_usage.reset(token)


def _local_usage(period: str) -> tuple[list[dict], list[dict]]:
    """The local agent's _usage_by_route, the same one all through one_reading."""
    read = _answer_usage.get()
    if read is None:
        return _usage_by_route(period)
    if period not in read:
        read[period] = _usage_by_route(period)
    return read[period]


def _earlier_sessions_used(period: str) -> int | None:
    """How many sessions started before the period were used in it, so the
    card can say their usage isn't in its figures. None when the state.db
    doesn't record when a session's usage was last added to (a Hermes from
    before session_model_usage.last_seen) or can't be read: the card then
    says nothing rather than claim none were left out."""
    cutoff = _period_cutoff(period)
    if not cutoff:
        return 0
    try:
        if "last_seen" not in state_db_columns("session_model_usage"):
            return None
        rows = query_state_db(
            EARLIER_SESSIONS_SQL.format(shown=visible_sessions_sql("s")), (cutoff, cutoff)
        )
    except StateDbUnavailable:
        return None
    except (sqlite3.Error, OSError):
        logger.warning("Cost card: couldn't count the earlier sessions used in the period", exc_info=True)
        return None
    return rows[0]["n"]


def _spent(route: dict) -> float:
    """The billed figure when Hermes has one, else its estimate."""
    return route["actual_cost_usd"] or route["estimated_cost_usd"] or 0.0


def _included(route: dict) -> bool:
    """Usage a subscription covered. On the first install, OpenRouter calls inside Codex
    sessions carry the subscription mode, and read as "included in
    subscription" on the OpenRouter card: so the route must be a subscription
    provider's too. Hermes prices a subscription route at $0, so one with a
    recorded cost was charged whatever its mode says."""
    return (
        route["billing_mode"] == SUBSCRIPTION_INCLUDED
        and route["billing_provider"] in SUBSCRIPTION_PROVIDERS
        and not _spent(route)
        and not route.get("billed")
    )


def _is_local_route(route: dict) -> bool:
    """Whether the route's calls went to a model on the agent's own machine:
    a loopback address, whichever way it is spelled."""
    try:
        host = urlsplit(route.get("billing_base_url") or "").hostname or ""
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _totals(sessions: list[dict], routes: list[dict]) -> dict:
    return {
        "cost_usd": round(sum(_spent(route) for route in routes), 4),
        "messages": sum(session["message_count"] or 0 for session in sessions),
        "sessions": len(sessions),
        "tokens": {
            key.removesuffix("_tokens"): sum(route[key] or 0 for route in routes)
            for key in TOKEN_KEYS
        },
    }


def _mirror_usage(agent: Agent, period: str) -> tuple[list[dict], list[dict]] | None:
    """The period's sessions and routes in a mirror's copy of its agent's
    state.db, None when there is no copy yet or it can't be read: the other
    agent's figures still show."""
    try:
        with agent_scope(agent):
            return _usage_by_route(period)
    except StateDbUnavailable:
        return None
    except (sqlite3.Error, OSError):
        logger.warning("Cost card: couldn't read %s's synced usage", agent.label, exc_info=True)
        return None


def _readings(period: str) -> list[tuple[Agent, tuple[list[dict], list[dict]] | None]]:
    """Each agent with the period's sessions and routes in its state.db, the
    local agent first; None for a mirror without a copy to read."""
    return [(agents.local_agent(), _local_usage(period)),
            *((agent, _mirror_usage(agent, period)) for agent in agents.mirror_agents())]


def _covered(route: dict, subscribed: set[str]) -> bool:
    """Whether a subscription paid for the route, in an agent's `subscribed`
    sessions (those with an included route): there an uncharged route on the
    subscription's provider is the subscription's too, since Hermes files a
    subscription model's title generation there without the subscription
    billing mode."""
    return (
        route["session_id"] in subscribed
        and route["billing_provider"] in SUBSCRIPTION_PROVIDERS
        and not _spent(route)
        and not route.get("billed")
    )


def _agent_models(routes: list[dict]) -> list[dict]:
    """An agent's usage per model, most tokens first, for its own card. A
    model is "included" when a subscription covered all of its usage, by the
    rule the card above it goes by (_covered)."""
    subscribed = {route["session_id"] for route in routes if _included(route)}
    groups = defaultdict(lambda: {"tokens": 0, "sessions": set(), "included": True})
    for route in routes:
        local = _is_local_route(route)
        provider = LOCAL_MODEL_LABEL if local else _provider_label(route["billing_provider"] or "unattributed")
        group = groups[route["model"] or "Unknown model", provider, local]
        tokens = sum(route[key] or 0 for key in TOKEN_KEYS)
        group["tokens"] += tokens
        group["sessions"].add(route["session_id"])
        if tokens or _spent(route):
            group["included"] = group["included"] and _covered(route, subscribed)
    rows = [
        {"model": model, "provider": provider, "local": local, "included": group["included"],
         "tokens": group["tokens"], "sessions": len(group["sessions"])}
        for (model, provider, local), group in groups.items() if group["tokens"]
    ]
    return sorted(rows, key=lambda row: row["tokens"], reverse=True)


def _subscription_coverage(routes: list[dict]) -> tuple[int, int]:
    """The sessions a subscription paid for all of, and the tokens it paid
    for (_covered). A session that also ran a local or free model, or was
    charged for a call, is not one, though its subscription calls' tokens
    count."""
    subscribed = {route["session_id"] for route in routes if _included(route)}
    used = [route for route in routes if _spent(route) or any(route[key] for key in TOKEN_KEYS)]
    outside = {route["session_id"] for route in used if not _covered(route, subscribed)}
    tokens = sum(route[key] or 0 for route in used if _covered(route, subscribed) for key in TOKEN_KEYS)
    return len(subscribed - outside), tokens


def _agent_share(agent: Agent, usage: tuple[list[dict], list[dict]] | None, earlier: int | None) -> dict:
    """One agent's part of the card's figures (the summary's "agents"), with
    the sessions it started before the period and used in it (`earlier`)."""
    sessions, routes = usage or ([], [])
    totals = _totals(sessions, routes)
    models = _agent_models(routes)
    included_sessions, included_tokens = _subscription_coverage(routes)
    return {
        "id": agent.id, "label": agent.label, "tag": agent.tag, "place": agent.place,
        "is_local": not agent.is_mirror,
        # False: a mirror with no copy to read. Its figures are zeros.
        "available": usage is not None,
        **totals,
        "total_tokens": sum(totals["tokens"].values()),
        # What a subscription covered (OpenAI Codex): the card says so rather
        # than show a $0 that reads as nothing used, and says "Included in
        # subscription" only when it covered all of the usage.
        "included_sessions": included_sessions,
        "included_tokens": included_tokens,
        "models": models[:AGENT_CARD_MODELS],
        "more_models": max(0, len(models) - AGENT_CARD_MODELS),
        "earlier_sessions": earlier,
        "sync": agent_sync.sync_status(agent) if agent.is_mirror else None,
    }


def get_cost_summary(period: str) -> dict:
    """The card's headline figures. With mirror agents set up (app/agents.py)
    they add every agent's usage, and "agents" has each one's share, the
    local agent's first; without, the summary is the local agent's alone and
    has no such key."""
    readings = _readings(period)
    shares = []
    for agent, usage in readings:
        with agent_scope(agent):
            earlier = _earlier_sessions_used(period) if usage is not None else None
        shares.append(_agent_share(agent, usage, earlier))
    # What the figures leave out, from the agents that can tell: None when
    # none can, so the card claims nothing.
    known = [share["earlier_sessions"] for share in shares if share["earlier_sessions"] is not None]
    summary = {
        "period": period,
        "sessions_label": PERIOD_SESSIONS_LABEL.get(period, PERIOD_SESSIONS_LABEL["day"]),
        "period_window": PERIOD_WINDOW.get(period, PERIOD_WINDOW["day"]),
        "earlier_sessions": sum(known) if known else None,
        "total_cost_usd": round(sum(share["cost_usd"] for share in shares), 4),
        "total_messages": sum(share["messages"] for share in shares),
        "total_sessions": sum(share["sessions"] for share in shares),
        "tokens": {
            key.removesuffix("_tokens"): sum(share["tokens"][key.removesuffix("_tokens")] for share in shares)
            for key in TOKEN_KEYS
        },
        "models": get_model_usage(period, readings),
    }
    if len(shares) > 1:
        summary["agents"] = shares
    return summary


def _model_rows(routes: list[dict], prices: dict, agent_tag: str | None = None) -> list[dict]:
    """One agent's usage per model and provider (get_model_usage's rows).
    A model run on the agent's own machine is named as that, apart from the
    same provider's remote usage, and has no list price: its file name may
    end like a listed model's id, which would price it as that model."""
    listed = {}
    groups = defaultdict(lambda: {
        "tokens": dict.fromkeys(TOKEN_KEYS, 0), "used_usd": 0.0, "list_value_usd": None,
        "included": False, "listed": None,
    })
    for route in routes:
        model = route["model"] or ""
        local = _is_local_route(route)
        group = groups[model, route["billing_provider"] or "", local]
        tokens = {key: route[key] or 0 for key in TOKEN_KEYS}
        for key in TOKEN_KEYS:
            group["tokens"][key] += tokens[key]
        group["used_usd"] += _spent(route)
        group["included"] = group["included"] or _included(route)
        if local or _spent(route) or route.get("billed") or not any(tokens.values()):
            continue
        if model not in listed:
            listed[model] = list_price(model, prices)
        if not listed[model]:
            continue
        group["listed"] = listed[model]
        group["list_value_usd"] = (group["list_value_usd"] or 0.0) + list_value(tokens, listed[model][1])
    return [
        {
            "model": model or "Unknown model",
            "provider": LOCAL_MODEL_LABEL if local else _provider_label(provider or "unattributed"),
            "tokens": {key.removesuffix("_tokens"): count for key, count in group["tokens"].items()},
            "total_tokens": sum(group["tokens"].values()),
            "used_usd": round(group["used_usd"], 4),
            "included": group["included"],
            "list_value_usd": None if group["list_value_usd"] is None else round(group["list_value_usd"], 4),
            # The listed model the value was priced as, and its $ per 1M tokens.
            "list_model": group["listed"] and group["listed"][0],
            "rates": group["listed"] and {
                key.removesuffix("_tokens"): group["listed"][1][key] for key in PRICE_FIELDS
            },
            # Only where they say something: one agent's rows are as before.
            **({"local": True} if local else {}),
            **({"agent_tag": agent_tag} if agent_tag else {}),
        }
        for (model, provider, local), group in groups.items()
        if group["used_usd"] or any(group["tokens"].values())
    ]


def get_model_usage(period: str, readings: list | None = None) -> dict:
    """The period's usage per model and provider, each priced as itself: from
    `readings` (_readings) where the caller has taken them, so that the table
    counts what the headline above it does.

    Hermes's own figure where it recorded one: its estimate at the model's
    price when each call was made. Where it recorded none (a subscription
    covered the call, or its provider has no price), the same tokens at the
    model's own list price, as `list_value_usd`: what they are worth, not a
    charge, so it never joins the spent total. The card used to show such
    usage as $0.00 next to its tokens, which read as one cheap rate for every
    model.
    """
    readings = readings or _readings(period)
    # Fetched here, as the local agent: the price list is nobody's in particular.
    prices = model_prices()
    # Every agent's models in one table, each row tagged with its agent when
    # there are several.
    rows = [row for agent, usage in readings if usage
            for row in _model_rows(usage[1], prices, agent.tag if len(readings) > 1 else None)]
    rows.sort(
        key=lambda row: (row["used_usd"] + (row["list_value_usd"] or 0.0), row["total_tokens"]),
        reverse=True,
    )
    rest = rows[MODEL_ROWS:]
    return {
        "rows": rows[:MODEL_ROWS],
        "more": {
            "count": len(rest),
            "total_tokens": sum(row["total_tokens"] for row in rest),
            "used_usd": round(sum(row["used_usd"] for row in rest), 4),
            "list_value_usd": round(sum(row["list_value_usd"] or 0.0 for row in rest), 4),
        } if rest else None,
        # What the usage a subscription covered is worth at list price: its
        # rows, listed or not. Whole rows, so the headline is the sum of what
        # the table shows (Hermes files a subscription model's title
        # generation without the subscription billing mode).
        "subscription_value_usd": round(
            sum(row["list_value_usd"] or 0.0 for row in rows if row["included"]), 4
        ),
    }


@ttl_cache(10)
def _other_cards(period: str) -> tuple[dict | None, list[dict]]:
    """The OpenRouter account, and the plan cards that aren't Hermes's
    figures: the account's credits, and the external agents' usage."""
    account = get_openrouter_account()
    cards = []
    if account:
        cards.append({
            "label": "OpenRouter Credits",
            "is_stub": False,
            "is_credits": True,
            "used": round(account["total_usage"], 2),
            "limit": round(account["total_credits"], 2),
            "remaining": round(account["remaining"], 2),
            "color": account["credits_color"],
        })
    codex_card = _codex_cli_card(period)
    if codex_card:
        cards.append(codex_card)
    cards.append(_claude_pro_card(period))
    cloud_card = _claude_cloud_card(period)
    if cloud_card:
        cards.append(cloud_card)
    return account, cards


def get_plan_cards(period: str) -> list[dict]:
    # What can take seconds comes first, so that the provider cards and the
    # headline, worked out right after them, count one reading. Kept 10 s of
    # their own, the cards said $1 of a provider under a headline of $5.
    account, other_cards = _other_cards(period)
    # Without Hermes's state.db (a fresh profile) the provider cards, which
    # are its figures, are left out; the cards read from elsewhere still show.
    try:
        _, routes = _local_usage(period)
        hermes_readable = True
    except StateDbUnavailable:
        routes, hermes_readable = [], False
    providers = defaultdict(lambda: {"used_usd": 0.0, "tokens": 0, "sessions": set(), "included": set(),
                                     "billed": set()})
    for route in routes:
        usage = providers[route["billing_provider"] or "unattributed"]
        usage["used_usd"] += _spent(route)
        usage["tokens"] += sum(route[key] or 0 for key in TOKEN_KEYS)
        usage["sessions"].add(route["session_id"])
        if _included(route):
            usage["included"].add(route["session_id"])
        if route.get("billed"):
            usage["billed"].add(route["session_id"])
    if account and hermes_readable:
        # The key's figure for the period is shown even when no Hermes session
        # used OpenRouter in it: the key is used outside Hermes too.
        providers.setdefault("openrouter", providers.default_factory())
    window = PERIOD_WINDOW.get(period, PERIOD_WINDOW["day"])
    cards = []
    for provider, usage in sorted(
        providers.items(), key=lambda item: (item[1]["used_usd"], item[1]["tokens"]), reverse=True
    ):
        card = {
            "label": _provider_label(provider),
            "used_usd": round(usage["used_usd"], 4),
            "sessions": len(usage["sessions"]),
            # Sessions whose usage here came with a subscription: "included",
            # not spent. Where a session's bill covers some of it, only partly.
            "included_sessions": len(usage["included"] - usage["billed"]),
            "partly_included": bool(usage["included"] & usage["billed"]),
            "tokens": usage["tokens"],
            # The sessions these figures are: those started in the period.
            "started_label": f"started {window}" if window else None,
            "is_stub": False,
            "api": None,
        }
        if provider == "openrouter" and account:
            # Year and all already show the key's lifetime usage: no second line.
            shows_lifetime = OPENROUTER_PERIOD_FIELD.get(period) == OPENROUTER_PERIOD_FIELD["all"]
            card["api"] = {
                "period_usage": round(account["key_usage"].get(period, 0.0), 2),
                "lifetime_usage": None if shows_lifetime else round(account["key_usage"]["all"], 2),
                "period_label": OPENROUTER_PERIOD_LABEL.get(period, period),
            }
        cards.append(card)
    return cards + other_cards


get_plan_cards.cache_clear = _other_cards.cache_clear


def _provider_label(provider: str) -> str:
    from app.services.model import FRIENDLY_PROVIDER_NAMES

    # .title() produced "Openrouter" / "Openai-Codex".
    return FRIENDLY_PROVIDER_NAMES.get(provider) or provider.replace("-", " ").replace("_", " ").title()


def _external_agent_card(agent: str, label: str, period: str) -> dict:
    """Aggregate message-time usage; never attribute a session's lifetime to today."""
    if agent not in {"claude", "codex"}:
        raise ValueError("Unsupported external agent")
    start, end = _period_cutoff(period), time.time()
    card = {
        "label": label, "is_stub": False, "is_external": True,
        "sessions": 0, "messages": 0, "tokens": 0,
        "main_tokens": 0, "subagent_tokens": 0, "main_messages": 0, "subagent_messages": 0,
        "unit_label": "msgs", "used_usd": 0.0, "api": None,
        "latest_title": None, "latest_project": None,
        "usage_available": False, "coverage_complete": False, "incomplete_sessions": 0, "imported_sessions": 0,
        "last_import": None, "import_stale": False, "note": None, "legacy_unattributed_threads": 0,
        "machine_imports": None,
    }
    if not DASHBOARD_DB.exists():
        card["note"] = "No transcript import yet."
        return card
    try:
        # Its own mode=ro connection read nothing after a killed writer left a
        # hot journal, until the next import opened the file.
        with closing(connect_read_only(DASHBOARD_DB)) as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            table = f"{agent}_sessions"
            if table in tables:
                card["imported_sessions"] = db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
            if "external_agent_events" not in tables:
                card["note"] = (
                    "Saved session summaries need a timestamped backfill."
                    if card["imported_sessions"] else "No transcript import yet."
                )
                return card
            state = None
            if "external_agent_import_state" in tables:
                state = db.execute(
                    "SELECT imported_at FROM external_agent_import_state WHERE agent=?",
                    (agent,),
                ).fetchone()
            # Why the import is not current: the importer's latest run, when it
            # failed after the last full import, imported nothing.
            failed_run = ""
            if "external_agent_import_runs" in tables:
                run = db.execute(
                    "SELECT ran_at, error FROM external_agent_import_runs WHERE agent=?",
                    (agent,),
                ).fetchone()
                if run and run["error"] and (not state or run["ran_at"] > state[0]):
                    failed_run = (f" The last run, {humanize_ago(run['ran_at'])}, imported nothing: "
                                  f"{run['error'].rstrip('.')}.")
            machines = []
            if "external_agent_import_machines" in tables:
                machines = _configured_machines(db, agent)
                card["machine_imports"] = _machine_imports(machines)
            has_events = db.execute(
                "SELECT 1 FROM external_agent_events WHERE agent=? LIMIT 1", (agent,)
            ).fetchone()
            if not state and not has_events:
                card["note"] = "No timestamped transcript import yet." + failed_run
                return card
            card["usage_available"] = True
            if state:
                card["last_import"] = datetime.fromtimestamp(state[0]).astimezone().strftime(
                    "%b %d %H:%M %Z"
                )
                # Every period runs to now, so each one lacks the usage since
                # a stale import, a period that shows no activity included.
                card["import_stale"] = end - state[0] > STALE_IMPORT_SECONDS
            # With several Macs, the import state is the latest import of
            # any: one fresh Mac's stood for another that was not read. One
            # Mac's import is the state, as before there were two.
            behind = _machines_behind(machines, start, end) if len(machines) > 1 else []
            # An import from before the period (23:56 for Day at 01:30) has
            # read none of it: no activity in it would be unconfirmed. So it
            # is when a run since the import failed: nothing read the rest.
            card["coverage_complete"] = (state is not None and not card["import_stale"]
                                         and state[0] >= start and not failed_run and not behind)
            # Messages and tokens alike: the headline counts main and subagent
            # work, and the main/subagent split adds up to it.
            row = db.execute(PERIOD_USAGE_SQL, (agent, start, end)).fetchone()
            card.update(dict(row))
            if table in tables:
                columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                # The prompt a title was cut from: only claude_sessions keeps it.
                prompt = "s.task" if "task" in columns else "NULL"
                latest = db.execute(f"""
                    SELECT s.title,s.project_path,{prompt},s.session_id FROM {table} s
                    JOIN external_agent_events e ON e.session_id=s.session_id
                    WHERE e.agent=? AND e.timestamp>=? AND e.timestamp<?
                    GROUP BY s.session_id ORDER BY MAX(e.timestamp) DESC LIMIT 1
                """, (agent, start, end)).fetchone()
                if latest:
                    title, card["latest_project"], task, session_id = latest
                    # The importers name a session without a word typed by its id.
                    card["latest_title"] = shown_title(title, task) if title != session_id else None
            note = "Message-time usage; streamed snapshots deduplicated."
            if table in tables:
                if "metadata_json" in columns:
                    # Only sessions active in the period: with events in it, or
                    # last active in it (their undated usage may fall in it).
                    # Counting every session warned on a Day without activity.
                    sql, params = PERIOD_SESSIONS_METADATA_SQL.format(table=table), (start, agent, start, end)
                    if "attribution_activity_at" in columns:
                        sql, params = sql + PERIOD_PENDING_READS_SQL, (*params, start)
                    for metadata_row in db.execute(sql, params):
                        try:
                            metadata = json.loads(metadata_row[0] or "{}")
                            incomplete = not isinstance(metadata, dict) or bool(
                                metadata.get("period_attribution_incomplete")
                            )
                        except (TypeError, ValueError):
                            incomplete = True
                            metadata = {}
                        if isinstance(metadata, dict):
                            history = metadata.get("unattributed_thread_history")
                            if isinstance(history, dict):
                                card["legacy_unattributed_threads"] += len(history)
                        card["incomplete_sessions"] += int(incomplete)
            if card["incomplete_sessions"]:
                card["coverage_complete"] = False
                note += f" {card['incomplete_sessions']} sessions have incomplete event attribution; totals may be lower bounds."
            # The latest import of several Macs is not a full one of them all.
            last_import = "the latest import" if len(machines) > 1 else "the last full import"
            if not state:
                lead = "Partial coverage: known reports only; a full transcript import is needed."
            elif card["import_stale"]:
                lead = (f"Stale: {last_import} was {humanize_ago(state[0])} (it runs hourly), "
                        "so recent usage may be missing.")
            elif state[0] < start:
                lead = (f"Partial coverage: {last_import} was {humanize_ago(state[0])}, "
                        "before this period began, so this period's usage may be missing.")
            elif behind:
                lead = (f"Partial coverage: {' and '.join(behind)}, so "
                        f"{'its' if len(behind) == 1 else 'their'} usage in this period may be missing.")
            else:
                lead = ""
            # A failed run is named whenever it is newer than the last full
            # import, not only once that import is stale: the hourly Codex
            # run fails most hours while the Mac sleeps.
            if lead or failed_run:
                note = (lead + failed_run).lstrip() + " " + note
            if card["legacy_unattributed_threads"]:
                note += (f" {card['legacy_unattributed_threads']} legacy subagent histories are preserved "
                         "but excluded from dated usage because own and inherited tokens cannot be safely separated.")
            if agent == "claude":
                note += (" Includes nested subagent tokens and both cache types."
                         " Msgs are typed prompts and replies, not tool results."
                         " Counts transcript replies only: side calls Claude Code records"
                         " only in its cost state (such as /insights) are not included.")
            else:
                note += " Cached input is not added twice."
                if table in tables:
                    missing = db.execute(f"""
                        SELECT COUNT(*) FROM {table} s WHERE NOT EXISTS (
                            SELECT 1 FROM external_agent_events e
                            WHERE e.agent=? AND e.session_id=s.session_id
                        )
                    """, (agent,)).fetchone()[0]
                    if missing:
                        note += f" {missing} catalog threads lack timestamped rollout coverage."
            card["note"] = note
    except sqlite3.Error:
        card["usage_available"] = False
        card["note"] = "Saved usage could not be read; totals are unavailable."
    return card


def _configured_machines(db: sqlite3.Connection, agent: str) -> list[sqlite3.Row]:
    """The Macs the importer reads now, by name: each one's last import
    (None yet: never) and latest run. A Mac never imported is one of them
    while the runs try it; a retired one (RETIRED_MACHINE_SECONDS) is not."""
    rows = db.execute(
        "SELECT machine, imported_at, ran_at, error FROM external_agent_import_machines"
        " WHERE agent=? ORDER BY machine",
        (agent,),
    ).fetchall()
    latest = max((row["ran_at"] for row in rows), default=0)
    return [row for row in rows if row["ran_at"] >= latest - RETIRED_MACHINE_SECONDS]


def _machine_imports(machines: list[sqlite3.Row]) -> str | None:
    """Each Mac's import, in brief, once the importer reads more than one
    ("Laptop 1 imported 12 minutes ago · Laptop 2 last imported 3 days ago").
    None for one machine: "Last full import" is its import."""
    if len(machines) < 2:
        return None
    return " · ".join(
        f"{row['machine']} not imported yet" if row["imported_at"] is None
        # Its latest run imported nothing: an import older than the others'.
        else f"{row['machine']} {'last imported' if row['error'] else 'imported'} {humanize_ago(row['imported_at'])}"
        for row in machines
    )


def _machines_behind(machines: list[sqlite3.Row], start: float, end: float) -> list[str]:
    """Each Mac whose store is not read for the period, and since when: never
    imported, an import the hourly runs should have replaced (stale), one
    from before the period began, or one that a run since then failed to
    replace. The rule one Mac's import is held to. Another Mac's import says
    nothing of it, however new and however empty."""
    behind = []
    for row in machines:
        imported_at = row["imported_at"]
        if imported_at is None:
            behind.append(f"{row['machine']} has not imported yet")
        elif end - imported_at > STALE_IMPORT_SECONDS:
            behind.append(f"{row['machine']} last imported {humanize_ago(imported_at)}")
        elif imported_at < start:
            behind.append(f"{row['machine']} last imported {humanize_ago(imported_at)}, before this period began")
        elif row["error"]:  # an import clears it
            behind.append(f"{row['machine']} last imported {humanize_ago(imported_at)} and could not be read since")
    return behind


def _codex_cli_card(period: str) -> dict:
    return _external_agent_card("codex", "Codex CLI / ChatGPT", period)


def _claude_pro_card(period: str) -> dict:
    # Always a card: a period without usage reads "No activity", never
    # "Not tracked" (the stub fallback this replaced).
    return _external_agent_card("claude", "Claude Pro", period)


# What deploy/receive_claude_cloud_usage.py stores its rows under, and the
# event_id of a row it made from an upload of a session's totals.
CLAUDE_CLOUD_AGENT = "claude_cloud"
UPLOADED_EVENT_LIKE = "usage:totals:%"
# After this long without a check-in one is missing, and the receiver itself
# keeps the gap as doubtful once it is back (its DOUBTFUL_AFTER_S: one and a
# half heartbeats). What was sent since may be lost, so a period is not covered
# from then on; the "receiver down" badge waits for STALE_IMPORT_SECONDS.
RECEIVER_SILENT_SECONDS = 450


def _outage_note(outages: list, doubtful: bool = False) -> str:
    """The card's words for the receiver's outages in the period, or for the
    gaps that may have been one (doubtful), or ""."""
    if not outages:
        return ""
    was, lost = (("may have been", "usage sent then may be missing") if doubtful
                 else ("was", "usage sent then was not recorded"))
    started, ended = (datetime.fromtimestamp(at).astimezone() for at in outages[-1])
    span = (f"{started.strftime('%b %d %H:%M')} to "
            f"{ended.strftime('%H:%M %Z' if ended.date() == started.date() else '%b %d %H:%M %Z')}")
    if len(outages) == 1:
        return f"The receiver {was} unreachable {span}; {lost}."
    times = "twice" if len(outages) == 2 else f"{len(outages)} times"
    return f"The receiver {was} unreachable {times} in this period, last {span}; {lost}."


def _untracked_note(since_at: float) -> str:
    """The card's words for a period that began before there was a receiver."""
    since = datetime.fromtimestamp(since_at).astimezone().strftime("%b %d %H:%M %Z")
    return f"The receiver has listened since {since}, after this period began; usage sent before then was not recorded."


# A project's upload of its threads' totals is late after this many of the
# intervals it said it comes at. Its project is taken to be retired, not late,
# once another project's upload came this long after its last: when every
# upload stopped none of them is, and the card goes on saying so. Longer than
# Month, so that a gap that lies in it is named, and than the 21 days after
# which a weekly upload, the rarest the receiver takes, is late.
UPLOAD_LATE_INTERVALS = 3
UPLOAD_RETIRED_SECONDS = 31 * 86400


def _uploading_projects(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """The projects that upload their threads' totals, with when each one's
    latest upload came and whether only a part of it did, the oldest first. A
    retired one (UPLOAD_RETIRED_SECONDS) is not among them."""
    # A store from a receiver without the column has whole uploads only.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(claude_cloud_uploads)")}
    partial_at = "partial_at" if "partial_at" in columns else "NULL"
    rows = db.execute(
        f"SELECT project, MAX(uploaded_at, COALESCE({partial_at}, 0)) AS arrived_at, interval_s,"
        f" {partial_at} IS NOT NULL AS in_part FROM claude_cloud_uploads ORDER BY arrived_at"
    ).fetchall()
    return [row for row in rows if rows[-1]["arrived_at"] - row["arrived_at"] < UPLOAD_RETIRED_SECONDS]


def _late_upload_note(late: list) -> str:
    """The card's words for the projects whose upload stopped coming, or ""."""
    if not late:
        return ""
    names = [f"{project or 'a project'} ({humanize_ago(uploaded_at)})" for project, uploaded_at in late]
    if len(names) == 1:
        project, uploaded_at = late[0]
        return (f"The usage upload from {project or 'a project'} last arrived {humanize_ago(uploaded_at)},"
                " so its threads' usage since then is missing.")
    return (f"Usage uploads are late from {len(names)} projects: {', '.join(names)}."
            " Their threads' usage since then is missing.")


def _partial_upload_note(partial: list) -> str:
    """The card's words for the projects whose latest upload lacks a post, or ""."""
    if not partial:
        return ""
    names = [f"{project or 'a project'} ({humanize_ago(arrived_at)})" for project, arrived_at in partial]
    if len(names) == 1:
        return (f"The latest usage upload from {names[0]} arrived only in part,"
                " so some of its threads' usage is missing.")
    return (f"The latest usage uploads from {len(names)} projects arrived only in part: {', '.join(names)}."
            " Some of their threads' usage is missing.")


def _awaited_upload_note(awaited: list) -> str:
    """The card's words for the projects whose next upload is still to bring
    the period's usage (their last came before it began), or ""."""
    if not awaited:
        return ""
    if len(awaited) == 1:
        project, uploaded_at = awaited[0]
        return (f"The usage upload from {project or 'a project'} last arrived {humanize_ago(uploaded_at)},"
                " before this period began, so its threads' usage in this period is not counted yet.")
    names = ", ".join(f"{project or 'a project'} ({humanize_ago(uploaded_at)})" for project, uploaded_at in awaited)
    return (f"The last usage uploads from {len(awaited)} projects came before this period began: {names}."
            " Their threads' usage in this period is not counted yet.")


def _claude_cloud_card(period: str) -> dict | None:
    """Usage Claude Code cloud sessions sent to the receiver on this machine
    (deploy/receive_claude_cloud_usage.py). None until a receiver has run
    here: a dashboard without one has no card to show.

    It arrives two ways. A session that exports telemetry reports each
    request as it makes it: nothing is read after the fact, so there is no
    import to be behind on, only a receiver that is listening or not. Its
    external_agent_import_state row is the last time it was (a heartbeat
    every few minutes), and what was sent while it was not is lost. A project
    thread cannot export, so a scheduled thread uploads every thread's running
    totals instead: an upload that comes late loses nothing, it only brings
    the usage later, and claude_cloud_uploads says when each project's last
    came.
    """
    start, end = _period_cutoff(period), time.time()
    card = {
        "label": "Claude Cloud", "is_stub": False, "is_external": True,
        "sessions": 0, "messages": 0, "tokens": 0,
        "main_tokens": 0, "subagent_tokens": 0, "main_messages": 0, "subagent_messages": 0,
        "unit_label": "msgs", "used_usd": 0.0, "api": None,
        "latest_title": None, "latest_project": None,
        "usage_available": False, "coverage_complete": False, "incomplete_sessions": 0, "imported_sessions": 0,
        "last_import": None, "import_stale": False, "note": None, "legacy_unattributed_threads": 0,
        "machine_imports": None,
        # The words that differ from an imported agent's card.
        "unavailable_text": "Nothing received yet",
        "sessions_text": "0 sessions", "import_label": "Last record received", "stale_label": "receiver down",
        # In place of the messages and sessions line where no message count
        # exists: an upload of totals says nothing of replies.
        "activity_text": None,
    }
    if not DASHBOARD_DB.exists():
        return None
    try:
        with closing(connect_read_only(DASHBOARD_DB)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"external_agent_events", "external_agent_import_state"} <= tables:
                return None
            state = db.execute(
                "SELECT imported_at FROM external_agent_import_state WHERE agent=?", (CLAUDE_CLOUD_AGENT,)
            ).fetchone()
            run = None
            if "external_agent_import_runs" in tables:
                run = db.execute(
                    "SELECT ran_at, error FROM external_agent_import_runs WHERE agent=?", (CLAUDE_CLOUD_AGENT,)
                ).fetchone()
            totals = None
            if "claude_cloud_sessions" in tables:
                totals = db.execute(
                    "SELECT COUNT(*), MIN(started_at), MAX(received_at) FROM claude_cloud_sessions"
                ).fetchone()
            if not state and not run and not (totals and totals[0]):
                return None
            listening_at = state[0] if state else None
            # No heartbeat for two hours: the receiver is stopped, or its
            # check of the published address keeps failing.
            card["import_stale"] = listening_at is None or end - listening_at > STALE_IMPORT_SECONDS
            # Not "down" yet, but what was sent since is already in doubt.
            silent = listening_at is None or end - listening_at > RECEIVER_SILENT_SECONDS
            failed_check = ""
            # At the same time as the last good one: the receiver was stopped.
            if run and run["error"] and (listening_at is None or run["ran_at"] >= listening_at):
                failed_check = (f" Its last check, {humanize_ago(run['ran_at'])}, failed: "
                                f"{run['error'].rstrip('.')}.")
            if listening_at is None:
                down = "The receiver on this machine has not checked in yet, so cloud usage may be missing."
            elif silent:
                down = (f"The receiver on this machine last checked in {humanize_ago(listening_at)}, "
                        "so cloud usage since then may be missing.")
            else:
                down = ""
            # When the receiver was not known to be up in the period (the
            # receiver keeps each gap once it is up again): what was sent then
            # is lost, or may be where a single check failed or was missing. A
            # store from a receiver without the table has none.
            outages, doubtful = [
                db.execute(f"SELECT started_at, ended_at FROM {table}"
                           " WHERE ended_at > ? AND started_at < ? ORDER BY started_at", (start, end)).fetchall()
                if table in tables else []
                for table in ("claude_cloud_outages", "claude_cloud_doubtful_gaps")
            ]
            gap = " ".join(filter(None, [_outage_note(outages), _outage_note(doubtful, doubtful=True)]))
            # Since when there has been a receiver at all. The first good
            # check of a new one says nothing of the hours before it. "All"
            # begins before any: its line says since when there is usage. A
            # store from a receiver without the table doesn't tell.
            since_at = (db.execute("SELECT MIN(started_at) FROM claude_cloud_tracking").fetchone()[0]
                        if "claude_cloud_tracking" in tables else None)
            untracked = since_at is not None and 0 < start < since_at
            # Each project that uploads its threads' totals, and those whose
            # upload has stopped coming (a store from a receiver without the
            # table has none).
            uploads = []
            if "claude_cloud_uploads" in tables:
                uploads = _uploading_projects(db)
            late, partial, awaited = [], [], []
            for project, arrived_at, interval_s, in_part in uploads:
                if end - arrived_at > UPLOAD_LATE_INTERVALS * max(interval_s or 0, 60):
                    late.append((project, arrived_at))
                elif in_part:
                    partial.append((project, arrived_at))
                # On time, but from before the period (22:00 for Day at 01:30): it
                # holds none of it, as an import from before it (_external_agent_card).
                elif arrived_at < start:
                    awaited.append((project, arrived_at))
            lead = " ".join(filter(None, [down.strip(), gap, failed_check.strip(),
                                          _untracked_note(since_at) if untracked else "", _late_upload_note(late),
                                          _partial_upload_note(partial), _awaited_upload_note(awaited)]))
            if not totals or not totals[0]:
                card["note"] = " ".join(filter(None, [
                    lead, "No cloud usage received yet. A cloud session reports once its environment"
                          " has the telemetry variables, and a project's threads once its upload runs"
                          " (deploy/INSTALL_IMPORTERS.md).",
                ]))
                return card
            session_count, first_at, received_at = totals
            card["usage_available"] = True
            card["imported_sessions"] = session_count
            since = datetime.fromtimestamp(first_at).astimezone().strftime("%b %d") if first_at else None
            card["sessions_text"] = (f"{session_count:,} session{'s' if session_count != 1 else ''}"
                                     + (f" since {since}" if since else ""))
            if received_at:
                card["last_import"] = datetime.fromtimestamp(received_at).astimezone().strftime("%b %d %H:%M %Z")
            # With the receiver silent, or its latest check failed, or down
            # for a while in the period, or maybe down (one check failed, and
            # the next was good), or not there yet when the period began, a
            # period that shows nothing may only
            # lack what was sent meanwhile, or what a project's next upload
            # brings: unconfirmed, not "No activity".
            card["coverage_complete"] = not (silent or failed_check or outages or doubtful or late or partial
                                             or awaited or untracked)
            card.update(dict(db.execute(PERIOD_USAGE_SQL, (CLAUDE_CLOUD_AGENT, start, end)).fetchone()))
            latest = db.execute("""
                SELECT s.title, s.project_path FROM claude_cloud_sessions s
                JOIN external_agent_events e ON e.session_id=s.session_id
                WHERE e.agent=? AND e.timestamp>=? AND e.timestamp<?
                GROUP BY s.session_id ORDER BY MAX(e.timestamp) DESC LIMIT 1
            """, (CLAUDE_CLOUD_AGENT, start, end)).fetchone()
            if latest:
                card["latest_title"], card["latest_project"] = latest
            # Threads read from their totals stay on the card once their
            # project's row is deleted (INSTALL_IMPORTERS.md, "To stop").
            if uploads or db.execute(
                "SELECT 1 FROM external_agent_events WHERE agent=? AND event_id LIKE ? LIMIT 1",
                (CLAUDE_CLOUD_AGENT, UPLOADED_EVENT_LIKE),
            ).fetchone():
                # Totals carry no message count: without one from telemetry
                # in the period, the line says sessions alone.
                if not card["messages"] and card["sessions"]:
                    card["activity_text"] = (f"{card['sessions']:,} active session"
                                             f"{'s' if card['sessions'] != 1 else ''}")
                card["note"] = " ".join(filter(None, [
                    lead,
                    f"Uploaded from each project's thread totals on a schedule{', since ' + since if since else ''}."
                    " New usage is dated at a thread's last activity before the upload."
                    " Includes subagent tokens and both cache types."
                    " Uploaded threads have no message count."
                    " Cloud sessions outside a reporting project or environment are not counted.",
                ]))
            else:
                card["note"] = " ".join(filter(None, [
                    lead,
                    f"Sent by each cloud session as it works{', since ' + since if since else ''}."
                    " Includes subagent tokens and both cache types."
                    " Msgs are prompts and model replies."
                    " Cloud sessions outside the reporting environment are not counted.",
                ]))
    except sqlite3.Error:
        card["usage_available"] = False
        card["note"] = "Saved usage could not be read; totals are unavailable."
    return card
