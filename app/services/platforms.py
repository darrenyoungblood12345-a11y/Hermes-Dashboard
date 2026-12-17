"""Platform connection status, derived from config.yaml + .env key presence.

"Configured" means Hermes has a credential for the platform: the env keys its
gateway enables that adapter on (`DISCORD_BOT_TOKEN`, not any key that merely
mentions the platform such as `SLACK_HOME_CHANNEL`), or a `token` / `api_key`
in the platform's `platforms.<id>` entry. Values are only checked for being
non-empty — never stored or shown — so a placeholder like `TELEGRAM_BOT_TOKEN=`
doesn't count. Hermes writes top-level `telegram:` / `slack:` / ... blocks of
default behaviour settings (require_mention, reactions) for every platform, so
those say nothing about setup. `platforms.<id>.enabled: true` without a
credential reads as configured but offline.
"""
import codecs
import json
import re
import secrets
import threading
import time

from app.agent_context import current_agent
from app.cache import ttl_cache
from app.config import HERMES_HOME, load_config_yaml
from app.hermes_cli import output_tail

ENV_PATH = HERMES_HOME / ".env"
# Hermes's record of the gateway process that runs (gateway/status.py): each
# gateway writes its pid and a start-time fingerprint into both at start,
# gateway_state.json all the while it runs (kept after it stops), gateway.pid
# beside its lock.
GATEWAY_STATE_PATH = HERMES_HOME / "gateway_state.json"
GATEWAY_PID_PATH = HERMES_HOME / "gateway.pid"
# python-dotenv's .env grammar (dotenv/parser.py), read by _parse_env.
_ENV_SPACE = re.compile(r"\s*")
_ENV_BLANKS = re.compile(r"[^\S\r\n]*")
_ENV_EXPORT = re.compile(r"(?:export[^\S\r\n]+)?")
_ENV_QUOTED_KEY = re.compile(r"'([^']+)'")
_ENV_KEY = re.compile(r"[^=\#\s]+")
_ENV_EQUALS = re.compile(r"=[^\S\r\n]*")
_ENV_SINGLE_QUOTED = re.compile(r"'((?:\\'|[^'])*)'")
_ENV_DOUBLE_QUOTED = re.compile(r'"((?:\\"|[^"])*)"')
_ENV_UNQUOTED = re.compile(r"[^\r\n]*")
_ENV_COMMENT = re.compile(r"\s+#.*")  # in an unquoted value
_ENV_LINE_END = re.compile(r"(?:[^\S\r\n]*#[^\r\n]*)?[^\S\r\n]*(?:\r\n|\n|\r|$)")
_ENV_REST_OF_LINE = re.compile(r"[^\r\n]*(?:\r|\n|\r\n)?")
_SINGLE_QUOTE_ESCAPES = re.compile(r"\\[\\']")
_DOUBLE_QUOTE_ESCAPES = re.compile(r"\\[\\'\"abfnrtv]")
# The keys Hermes strips non-ASCII from on load (hermes_cli/env_loader.py
# _CREDENTIAL_SUFFIXES): their values become HTTP headers, and a curly quote
# or zero-width space pasted in with a token would break the request.
_CREDENTIAL_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_KEY")

# credential_keys: every one must be set, as in the gateway's env enablement
# (gateway/config_env.py). WhatsApp's Baileys bridge has a flag, not a token.
PLATFORMS = [
    {"id": "discord", "name": "Discord", "credential_keys": ("DISCORD_BOT_TOKEN",)},
    {"id": "telegram", "name": "Telegram", "credential_keys": ("TELEGRAM_BOT_TOKEN",)},
    {"id": "slack", "name": "Slack", "credential_keys": ("SLACK_BOT_TOKEN",)},
    {"id": "whatsapp", "name": "WhatsApp", "credential_keys": ("WHATSAPP_ENABLED",)},
    {"id": "signal", "name": "Signal", "credential_keys": ("SIGNAL_HTTP_URL", "SIGNAL_ACCOUNT")},
]


class _EnvSyntaxError(Exception):
    """A .env binding python-dotenv can't parse either."""


def _parse_env(text: str) -> list[tuple[str, str | None]]:
    """(key, value) for each binding of a .env file's text, in file order, read
    by python-dotenv's grammar (dotenv/parser.py): Hermes loads its .env with
    it, so a value reads here as Hermes reads it. A quoted value is what lies
    between its quotes, with dotenv's escapes; a comment after the closing
    quote is no part of it (`GITHUB_TOKEN="abc" # account` came out as `abc"`,
    and the Repos tab sent that to GitHub). An unquoted value ends at a `#`
    after whitespace. A key without `=` has the value None, and a binding
    dotenv can't parse (an unclosed quote, text after a closing quote) is
    left out, as dotenv leaves it unset. dotenv's `${VAR}` expansion isn't
    done: it depends on the loading process's environment."""
    pairs, pos = [], 0

    def read(regex: re.Pattern) -> re.Match:
        nonlocal pos
        match = regex.match(text, pos)
        if match is None:
            raise _EnvSyntaxError
        pos = match.end()
        return match

    while pos < len(text):
        try:
            read(_ENV_SPACE)
            if pos >= len(text):
                break
            read(_ENV_EXPORT)
            key = value = None
            if text[pos:pos + 1] == "'":
                key = read(_ENV_QUOTED_KEY).group(1)
            elif text[pos:pos + 1] != "#":  # a comment line has no key
                key = read(_ENV_KEY).group(0)
            read(_ENV_BLANKS)
            if text[pos:pos + 1] == "=":
                read(_ENV_EQUALS)
                quote = text[pos:pos + 1]
                if quote == "'":
                    value = _SINGLE_QUOTE_ESCAPES.sub(_unescape, read(_ENV_SINGLE_QUOTED).group(1))
                elif quote == '"':
                    value = _DOUBLE_QUOTE_ESCAPES.sub(_unescape, read(_ENV_DOUBLE_QUOTED).group(1))
                else:
                    value = _ENV_COMMENT.sub("", read(_ENV_UNQUOTED).group(0)).rstrip()
            read(_ENV_LINE_END)
        except _EnvSyntaxError:
            read(_ENV_REST_OF_LINE)
            continue
        if key is not None:
            pairs.append((key, value))
    return pairs


def _unescape(match: re.Match) -> str:
    return codecs.decode(match.group(0), "unicode-escape")


def _decode_env(raw: bytes) -> str:
    """A .env file's text, decoded as Hermes decodes it (env_loader.py
    _parse_dotenv_file): UTF-8 without a leading BOM, which would otherwise
    stick to the first key's name, and Latin-1 for a file that isn't UTF-8,
    so one cp1252 byte in a comment doesn't hide every key."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.removeprefix(codecs.BOM_UTF8).decode("latin-1")


def _as_loaded(key: str, value: str | None) -> str | None:
    """A value as Hermes has it once loaded: a credential's non-ASCII stripped
    (env_loader.py _sanitize_loaded_credentials)."""
    if value is None or value.isascii() or not key.endswith(_CREDENTIAL_SUFFIXES):
        return value
    return value.encode("ascii", errors="ignore").decode("ascii")


def _env_values(path=None) -> dict[str, str | None]:
    """The .env file's keys and values as Hermes loads them: decoded as it
    decodes the file, parsed by its grammar (_parse_env), the last binding of
    a key winning, and a credential's non-ASCII stripped. An unreadable or
    missing file has none, and so does a mirror: another agent's .env values
    never leave its machine (its key names do, env_key_names)."""
    if current_agent().is_mirror:
        return {}
    try:
        raw = (path or ENV_PATH).read_bytes()
    except OSError:
        return {}
    return {key: _as_loaded(key, value) for key, value in _parse_env(_decode_env(raw))}


def env_key_names(path=None) -> set[str]:
    """Names of the .env keys that have a non-empty value (quotes, comments
    and an `export ` prefix are tolerated). The values themselves are
    discarded. An explicit off flag (`WHATSAPP_ENABLED=false`) counts as unset.
    A mirror's come from the list its sync kept (env_keys.json), whatever
    *path* says: that is the local agent's file."""
    agent = current_agent()
    if agent.is_mirror:
        try:
            names = json.loads((agent.home / "env_keys.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()
    return {
        key for key, value in _env_values(path).items()
        if value and value.lower() not in {"false", "no", "off", "0"}
    }


def env_value(name: str, path=None) -> str:
    """The value Hermes loads from .env for the key `name`, or "" when no
    binding sets it (or one sets it empty). The key matches exactly, case
    and all, with or without `export `; the last binding of it wins. The
    value is as _env_values reads it: without its quotes or a trailing
    comment, a credential's non-ASCII stripped, `${VAR}` left as written.
    Only for a credential the dashboard itself must use (the Repos tab's
    GITHUB_TOKEN, the cost card's OPENROUTER_API_KEY): callers keep it
    server-side, out of pages, logs and error text."""
    return _env_values(path).get(name) or ""


def as_bool(value) -> bool:
    """YAML/CLI booleans: a quoted "false" must not read as enabled."""
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "on", "1"}
    return bool(value)


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


# For each platform toggled since the gateway last started: whether it was
# enabled before the first toggle, i.e. what the running gateway still has.
# The switch shows the new setting; the status (and so the connected count)
# stays what is running until the restart. A platform whose two differ is
# pending, and while one is, the card offers Apply (switched back, it isn't).
# Purely a UI hint — the gateway only reads platform config at startup.
running_enabled: dict[str, bool] = {}
# Which gateway process ran when the first of those toggles was made
# (gateway_identity). Another one since has read the new settings, so they are
# forgotten then, however it was restarted: Apply, `hermes gateway restart`, a
# self-update, from Discord.
running_gateway: tuple | None = None

# The last connections action's outcome, kept until the next action so the
# 60 s Connections poll doesn't wipe it: a failed toggle/Apply message, or
# when the gateway restarted (keyboard focus rests on that badge after Apply).
last_action_error: str | None = None
gateway_restarted_at: float | None = None
# Hermes v0.23 refuses `hermes gateway restart` while the gateway runs live
# sessions (chat turns, cron runs, background delegations) when it has no
# terminal to ask on (gateway_lifecycle_guards.refuse_while_sessions_live):
# what it said and when, {"count", "work", "id", "at"}, until the next action
# or REFUSAL_TTL_S (fresh_restart_refusal). The card says so and offers to
# restart anyway (`--yes`), for that refusal by its id (restart_anyway).
restart_refusal: dict | None = None
# When Apply started a gateway restart that hasn't ended yet, and whether it
# was "Restart anyway" (`--yes`): then Hermes's graceful restart lets running
# turns finish first (agent.restart_after_turn_timeout, 30 min by default).
# A plain Apply only gets that far with nothing live, so it is just slow.
# Cleared when that `hermes gateway restart` ends (gateway_restart_ended).
gateway_restart_requested_at: float | None = None
gateway_restart_forced: bool = False
# Apply's request threads and the reaper thread of the restart it left
# running (gateway_restart_ended) both change the restart state above.
_restart_lock = threading.Lock()

# The restart note is process-wide, so every viewer sees it: it shows its age
# and goes after a few minutes, like the Tasks card's action note.
RESTART_NOTE_TTL_S = 5 * 60
# How long a refusal stands, and "Restart anyway" with it: what was live then
# says less and less of what `--yes` would interrupt now.
REFUSAL_TTL_S = 2 * 60
# How many of the live sessions Hermes named the card lists.
REFUSAL_WORK_SHOWN = 4
# How long a restart (restart_gateway) waits for `hermes gateway restart`:
# time to refuse (Hermes v0.23 does at once while the gateway runs live
# sessions) or to restart a gateway with nothing to wait for. Past it, the
# restart runs on in the background: a slow one, or "Restart anyway" letting
# running turns finish.
GATEWAY_RESTART_FAIL_FAST_S = 15
_REFUSAL_RE = re.compile(r"Refusing to restart the gateway: (\d+) live session")
_REFUSAL_FLAG_RE = re.compile(r"gateway restart --yes\s+# interrupts (\d+) live session")
# What names a live session in Hermes's refusal for as long as it runs: its
# kind and id (update_cmd_drain_report.describe_active_work_unit: `chat turn
# local-3f2a9c pid 812, running 1m05s [model …, tool …]`, `cron job
# 64f44a679e29 (name) in-process pid 812, running 12s`, `background
# delegation 7d41c2e9a0 pid 812, running 40s [goal]`), not its pid, how long
# it has run, or the rest. Hermes's `?` for a missing id names nothing, nor
# does any other kind (`{kind} run`, whose session is optional, so `pid` would
# pass for one) or a gateway that names none (`N active agent run(s) …`).
_WORK_ID_RE = re.compile(r"(chat turn|cron job|background delegation) ([\w.:-]+)(?=[\s,(]|\Z)")


def recent_gateway_restart() -> int | None:
    """Seconds since the dashboard restarted the gateway while that is under
    RESTART_NOTE_TTL_S, else None."""
    if gateway_restarted_at is None:
        return None
    age = time.time() - gateway_restarted_at
    return int(age) if age <= RESTART_NOTE_TTL_S else None


def gateway_restart_request_age() -> int | None:
    """Seconds since Apply started a gateway restart that is still under
    way, else None."""
    if gateway_restart_requested_at is None:
        return None
    return max(0, int(time.time() - gateway_restart_requested_at))


def fresh_restart_refusal() -> dict | None:
    """Hermes's refusal to restart, while it is fresh (REFUSAL_TTL_S), else None."""
    refusal = restart_refusal
    if refusal is None or time.time() - refusal.get("at", 0) > REFUSAL_TTL_S:
        return None
    return refusal


def connections_card_state() -> dict:
    """The kept outcome partials/connections.html shows, on the polls as on
    the actions."""
    refusal = fresh_restart_refusal()
    return {
        "action_error": last_action_error,
        "restart_refusal": refusal,
        # Restart anyway asks again while that work is live: the card says why.
        "refusal_unnamed_work": refusal is not None and unnamed_work(refusal),
        "restarted_age_s": recent_gateway_restart(),
        "restart_requested_age_s": gateway_restart_request_age(),
        "restart_forced": gateway_restart_forced,
    }


def parse_restart_refusal(output: str) -> dict | None:
    """Hermes's refusal to restart a gateway with live sessions, from what
    `hermes gateway restart` printed: {"count": how many, "work": the ones it
    names (`  • chat turn …`, `  • cron job … (name)`)}; None for any other
    failure. The count is read from the refusal's first line or, when an
    error kept only its end (output_tail), from the `--yes` hint's."""
    found = _REFUSAL_RE.search(output) or _REFUSAL_FLAG_RE.search(output)
    if not found:
        return None
    work = [line.strip()[1:].strip() for line in output.splitlines() if line.strip().startswith("•")]
    return {"count": int(found.group(1)), "work": work}


def begin_gateway_restart(force: bool = False) -> bool:
    """Apply: a gateway restart is asked for (`force`: with `--yes`), which
    is now the connections' outcome. False, changing nothing, while the one
    Apply started before is still under way: Hermes refuses a second restart
    then, and that refusal (an Apply from a tab that still showed the button)
    put "gateway restart failed" and Apply back on every viewer's card,
    though the first restart still came."""
    global gateway_restart_requested_at, gateway_restart_forced, gateway_restarted_at
    global last_action_error, restart_refusal
    with _restart_lock:
        if gateway_restart_requested_at is not None:
            return False
        last_action_error = None
        restart_refusal = None
        gateway_restarted_at = None
        gateway_restart_requested_at = time.time()
        gateway_restart_forced = force
        return True


def gateway_restart_ended(error: str | None) -> None:
    """The `hermes gateway restart` Apply asked for has ended (start_hermes
    on_exit, from its reaper thread, or Apply itself when it ended at once):
    the gateway runs config.yaml's settings now, and an earlier failure no
    longer stands; or the restart failed and the toggles stay pending. A
    refusal for live sessions is kept as such (parse_restart_refusal); any
    other failure is told by its end (output_tail), where Hermes says why."""
    global gateway_restart_requested_at, gateway_restart_forced, gateway_restarted_at
    global last_action_error, restart_refusal
    with _restart_lock:
        gateway_restart_requested_at = None
        gateway_restart_forced = False
        restart_refusal = None
        if error is None:
            forget_running_settings()
            gateway_restarted_at = time.time()
            last_action_error = None
        elif (refusal := parse_restart_refusal(error)) is not None:
            # Its id is what "Restart anyway" agrees to (restart_anyway): a
            # refusal recorded since is another question.
            restart_refusal = {**refusal, "id": secrets.token_urlsafe(12), "at": time.time()}
            last_action_error = None
        else:
            last_action_error = f"gateway restart failed: {output_tail(error, 200)}"
    get_platform_statuses.cache_clear()


def restart_gateway(forced: bool, *, start=None, wait_s: float | None = None) -> str | None:
    """`hermes gateway restart` (`forced`: with `--yes`): the error of one
    that failed or was refused at once, else None. With `--yes`, Hermes's
    graceful restart lets running turns finish first (up to
    agent.restart_after_turn_timeout, 30 min by default), and `hermes gateway
    restart` waits with it, so a restart still going after the fail-fast wait
    (`wait_s`, GATEWAY_RESTART_FAIL_FAST_S) runs on in the background.
    Recorded before the start: a restart that ends just after the wait records
    its own outcome (gateway_restart_ended), which must not be overwritten
    here. `start` runs the CLI (hermes_cli.start_hermes, read at call time).

    Shared by the Connections card's Apply (routers/actions.py) and web
    chat's /restart (hermes_side_commands.py)."""
    if start is None:
        from app import hermes_cli

        start = hermes_cli.start_hermes
    if not begin_gateway_restart(force=forced):
        # One started earlier is still under way: answered with it, and no
        # second `hermes gateway restart`, which Hermes would refuse.
        return None
    args = ("gateway", "restart", "--yes") if forced else ("gateway", "restart")
    try:
        finished = start(
            *args, wait_s=GATEWAY_RESTART_FAIL_FAST_S if wait_s is None else wait_s,
            on_exit=gateway_restart_ended,
        ) is not None
    except Exception as e:
        # A refusal or a failure: the toggles stay pending, so the card still
        # offers Apply. The error is told by its end (output_tail), where
        # Hermes says why; a refusal names the live sessions, and is read
        # whole (start_hermes's HermesCommandFailed keeps what Hermes printed):
        # past four of them, the end lost the first it named, which "Restart
        # anyway" then couldn't tell from work started since.
        output = getattr(e, "output", None)
        error = output if isinstance(output, str) and parse_restart_refusal(output) else str(e)
        gateway_restart_ended(error)
        return error
    if finished:
        gateway_restart_ended(None)
    return None


def _work_id(line: str) -> str | None:
    found = _WORK_ID_RE.match(line)
    return found.group(0) if found else None


def _named_work(refusal: dict) -> set | None:
    """The _work_id of each live session *refusal* counts, or None when it
    names any otherwise (_WORK_ID_RE), or fewer than it counts: that work
    can't be told from work that started since."""
    named = {_work_id(str(line)) for line in refusal.get("work") or []}
    return None if None in named or len(named) != int(refusal.get("count") or 0) else named


def unnamed_work(refusal: dict) -> bool:
    """Whether Restart anyway for *refusal* asks again while all it counts
    is live: it names work the dashboard can't identify (_named_work)."""
    return _named_work(refusal) is None


def _only_work_shown(again: dict, shown: dict) -> bool:
    """Whether Hermes's refusal now (*again*) counts no more live sessions
    than the refusal the user was shown (*shown*), each one that refusal
    named, by _work_id (_named_work)."""
    live = _named_work(again)
    if live is None or again["count"] > int(shown.get("count") or 0):
        return False
    return live <= {_work_id(str(line)) for line in shown.get("work") or []}


def restart_anyway(refusal_id: str, *, start=None, wait_s: float | None = None,
                   only_if_pending: bool = True) -> str | None:
    """"Restart anyway": `--yes`, for the refusal the user was shown
    (*refusal_id*, the id gateway_restart_ended recorded it with) while it is
    still the one on record, and fresh (REFUSAL_TTL_S), and, with
    `only_if_pending` (the Connections card), a restart is still pending.
    Hermes is asked again first (a plain restart: it restarts if nothing is
    live any more, or refuses again, naming what is), and `--yes` follows
    only if each session live by then is one that refusal named, and no
    more than it counted (_only_work_shown): a count alone let a chat turn
    that started since, in place of one that ended, be interrupted unseen.
    Otherwise nothing is forced, and Hermes's new refusal, now on record, is
    the question: a card left open for hours, one another tab's Apply has
    made out of date, a refusal recorded since, work Hermes doesn't name.
    Without the id (empty, another refusal's, a card rendered before it
    posted one) nothing was agreed. The error of the last attempt, or None
    (restarted, under way, or nothing to force)."""
    from app.services.connections import get_connections_summary

    if only_if_pending and not get_connections_summary()["pending_restart"]:
        return None  # restarted since (another tab's Apply): nothing to force
    refusal = fresh_restart_refusal()
    shown = refusal if refusal is not None and refusal_id and refusal.get("id") == refusal_id else None
    error = restart_gateway(False, start=start, wait_s=wait_s)
    again = parse_restart_refusal(error) if error else None
    if shown is not None and again is not None and _only_work_shown(again, shown):
        return restart_gateway(True, start=start, wait_s=wait_s)
    return error


def gateway_identity() -> tuple | None:
    """The gateway process that runs, or ran last, as Hermes records it:
    (pid, start-time fingerprint) from gateway_state.json, else gateway.pid.
    None when neither has one (no gateway has run, or an older Hermes).

    A new gateway process rewrites both at its start, so a change says it
    restarted. state.db's gateway_heartbeats said nothing of the kind: it has
    a row for every TUI, web-dashboard and gateway backend, each started at
    its first connection, so the newest start was any of them."""
    for path in (GATEWAY_STATE_PATH, GATEWAY_PID_PATH):
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(record, int) and not isinstance(record, bool):
            record = {"pid": record}  # a bare pid, as older gateways wrote it
        pid = record.get("pid") if isinstance(record, dict) else None
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            return pid, record.get("start_time")
    return None


def forget_running_settings() -> None:
    """The gateway has restarted: it runs what config.yaml says now."""
    global running_gateway
    running_enabled.clear()
    running_gateway = None


def forget_if_gateway_restarted() -> None:
    """Forget running_enabled once another gateway process runs than when
    the first toggle was made. With no record of one, it stays until the
    dashboard's Apply."""
    if not running_enabled:
        return
    current = gateway_identity()
    if current is not None and current != running_gateway:
        forget_running_settings()


def record_toggle(platform_id: str, was_enabled: bool) -> None:
    """After a toggle wrote config.yaml: the platform's setting before it
    (`was_enabled`) is what the running gateway has, unless an earlier toggle
    since the gateway started already said so."""
    global running_gateway, restart_refusal
    forget_if_gateway_restarted()
    restart_refusal = None  # the toggle is the outcome now
    if not running_enabled:
        running_gateway = gateway_identity()
    running_enabled.setdefault(platform_id, was_enabled)


def _platform_entries(config: dict, platform_id: str) -> list[dict]:
    """The platform's gateway entries: platforms.<id>, then gateway.platforms.<id>."""
    blocks = _mapping(config.get("platforms")), _mapping(_mapping(config.get("gateway")).get("platforms"))
    return [block[platform_id] for block in blocks if isinstance(block.get(platform_id), dict)]


def _explicit_enabled(config: dict, platform_id: str):
    """The explicit platforms.<id>.enabled flag, or None when unset.
    An explicit false beats token-presence auto-enable (gateway #41112)."""
    for entry in _platform_entries(config, platform_id):
        if "enabled" in entry:
            return as_bool(entry["enabled"])
    return None


def _has_credentials(config: dict, env_keys: set[str], platform: dict) -> bool:
    if all(key in env_keys for key in platform["credential_keys"]):
        return True
    return any(entry.get("token") or entry.get("api_key") for entry in _platform_entries(config, platform["id"]))


def _settings(config: dict, env_keys: set[str], platform: dict) -> tuple[bool, bool]:
    """(has credentials, enabled in config) for one platform."""
    has_creds = _has_credentials(config, env_keys, platform)
    explicit = _explicit_enabled(config, platform["id"])
    return has_creds, explicit if explicit is not None else has_creds


def configured_enabled(platform_id: str) -> bool:
    """Whether config.yaml enables the platform now, bypassing the 30 s
    status cache."""
    platform = next(p for p in PLATFORMS if p["id"] == platform_id)
    return _settings(load_config_yaml(), env_key_names(), platform)[1]


@ttl_cache(30)
def get_platform_statuses() -> list[dict]:
    # What the gateway runs, and its restarts, are the local agent's: a
    # mirror's platforms are as its config.yaml has them.
    mirror = current_agent().is_mirror
    if not mirror:
        forget_if_gateway_restarted()
    config = load_config_yaml()
    env_keys = env_key_names()
    statuses = []
    for platform in PLATFORMS:
        has_creds, enabled = _settings(config, env_keys, platform)
        running = enabled if mirror else running_enabled.get(platform["id"], enabled)
        if has_creds and running:
            status = "connected"
        elif has_creds or enabled:
            status = "configured_offline"
        else:
            status = "not_configured"
        statuses.append({
            "id": platform["id"],
            "name": platform["name"],
            "configured": has_creds,
            "enabled": enabled,
            # Toggled, and the running gateway has the other setting.
            "pending": running != enabled,
            "status": status,
        })
    return statuses
