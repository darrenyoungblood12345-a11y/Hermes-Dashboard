"""`doctor`: what is wrong with this install, and what to do about it.

Read-only: it creates, changes and deletes nothing, in the Hermes home, the
data folder or anywhere else. So it imports nothing of app that does
(app.config creates the data folder as it is imported), opens state.db so
that SQLite makes no -wal or -shm file beside it, and only tries the address
with a socket it lets go of.

Each check is a dict: name, status (ok, warn, fail), a one-line message, and
for one that is not ok, what to do about it (fix).
"""
import errno
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from app import settings as app_settings
from app.cli import DEFAULT_WAIT_S, REPO_ROOT, serve, state_schema

OK, WARN, FAIL = "ok", "warn", "fail"
MIN_PYTHON = (3, 11)
# chat.py's _marks_message_ids and the ACP bridge need v0.23's behaviour.
MIN_HERMES = (0, 23)
HERMES_TIMEOUT_S = 15
HEALTHZ_TIMEOUT_S = 2.0
# The "v0.23.1" in `hermes --version` output ("Hermes Agent v0.23.1 (2026.11.1) ·
# upstream ..."). A copy of the version core in app/services/version.py,
# which can't be imported here: it imports app.config.
HERMES_VERSION_RE = re.compile(r"\bv(\d+)\.(\d+)\.(\d+)[0-9A-Za-z.+-]*")
# Who a Board card can name besides the Hermes agents (app/services/board.py
# FIXED_PEOPLE and ANYONE, which can't be imported here either).
BOARD_FIXED_IDS = {"claude", "codex", *app_settings.RESERVED_AGENT_IDS}
# Where a dashboard listening on every address answers from this machine.
LOCAL_ADDRESS_FOR = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}


def check(name: str, status: str, message: str, fix: str | None = None) -> dict:
    return {"name": name, "status": status, "message": message, "fix": fix if status != OK else None}


def check_python(version_info=sys.version_info) -> dict:
    found = ".".join(str(part) for part in version_info[:3])
    if tuple(version_info[:2]) >= MIN_PYTHON:
        return check("python", OK, f"Python {found}")
    wanted = ".".join(str(part) for part in MIN_PYTHON)
    return check(
        "python", FAIL, f"Python {found} is too old: the dashboard needs {wanted} or newer.",
        f"Install Python {wanted} or newer, then run `uv sync` in {REPO_ROOT}.",
    )


def check_settings(settings: app_settings.Settings) -> list[dict]:
    path = app_settings.settings_path()
    if settings.source is not None:
        first = check("settings", OK, f"Settings file: {path}")
    elif path.exists():
        # There, but it could not be read: the problem below says why.
        first = check("settings", WARN, f"Settings file: {path} (not read)", f"Check {path} can be read.")
    else:
        first = check("settings", OK, f"No settings file at {path}: every setting is at its default.")
    problems = [check("settings", WARN, problem, f"Edit {path}.") for problem in settings.problems]
    return [first, *problems]


def check_hermes_home() -> dict:
    home = app_settings.hermes_home()
    if home.is_dir():
        return check("hermes home", OK, f"Hermes home: {home}")
    return check(
        "hermes home", FAIL, f"No Hermes home at {home}.",
        f"Install Hermes and run it once, or set {app_settings.HERMES_HOME_ENV} to where it lives.",
    )


def _read_only_uri(path: Path) -> str:
    """A URI that opens state.db without writing anything. Read-only SQLite
    still makes a WAL database's -wal and -shm files when they aren't there
    (and leaves them behind), so with no -shm (no Hermes has it open) the
    file is opened as immutable, which makes none. With one, a writer may be
    live and the newest schema may be in its -wal: read through it."""
    uri = f"file:{quote(str(path))}?mode=ro"
    return uri if Path(f"{path}-shm").exists() else uri + "&immutable=1"


def state_db_columns(path: Path) -> dict[str, set[str]]:
    """table -> its columns, for the tables the dashboard reads that are there."""
    wanted = set(state_schema.NEEDED) | set(state_schema.USED_IF_THERE)
    conn = sqlite3.connect(_read_only_uri(path), uri=True, timeout=3)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {
            table: {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            for table in sorted(tables & wanted)
        }
    finally:
        conn.close()


def _gap_text(gaps: dict[str, list[str]], columns: dict[str, set[str]]) -> str:
    """"the table x, sessions.y, sessions.z": a table that isn't there at all is named once."""
    parts = []
    for table, lacking in gaps.items():
        if table in columns:
            parts.extend(f"{table}.{column}" for column in lacking)
        else:
            parts.append(f"the table {table}")
    return ", ".join(parts)


def check_state_db() -> dict:
    path = app_settings.hermes_home() / "state.db"
    if not path.exists():
        return check(
            "state.db", WARN, f"No state.db at {path} yet: the pages show no chats until Hermes has had one.",
            "Run a chat in Hermes once (`hermes chat`), or check the Hermes home is the right one.",
        )
    try:
        columns = state_db_columns(path)
    except sqlite3.Error as error:
        return check(
            "state.db", FAIL, f"{path} can't be read: {error}.",
            "Check the file is Hermes's session database and that this user can read it.",
        )
    needed = state_schema.missing(columns, state_schema.NEEDED)
    if needed:
        return check(
            "state.db", FAIL, f"{path} lacks what the dashboard reads: {_gap_text(needed, columns)}.",
            "Update Hermes to v0.23 or newer (`hermes update`).",
        )
    optional = state_schema.missing(columns, state_schema.USED_IF_THERE)
    if optional:
        return check(
            "state.db", WARN,
            f"{path} is from an older Hermes: it lacks {_gap_text(optional, columns)}, so some details are left out.",
            "Update Hermes (`hermes update`).",
        )
    return check("state.db", OK, f"{path} has every table and column the dashboard reads.")


def hermes_version_output(program: str, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        [program, "--version"], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
    )


def check_hermes_program(settings: app_settings.Settings, run: Callable = hermes_version_output) -> dict:
    program = app_settings.hermes_bin(settings)
    fix = f"Install Hermes, or set hermes.bin in {app_settings.settings_path()} to where its `hermes` program is."
    try:
        result = run(program, HERMES_TIMEOUT_S)
    except FileNotFoundError:
        return check("hermes program", FAIL, f"No Hermes program at {program}.", fix)
    except PermissionError:
        return check("hermes program", FAIL, f"{program} can't be run by this user.", fix)
    except subprocess.TimeoutExpired:
        return check(
            "hermes program", FAIL, f"`{program} --version` did not answer within {HERMES_TIMEOUT_S} seconds.",
            "Run it yourself to see why it hangs.",
        )
    except OSError as error:
        return check("hermes program", FAIL, f"{program} can't be run: {error.strerror or error}.", fix)
    if result.returncode != 0:
        said = next((line.strip() for line in (result.stderr or result.stdout or "").splitlines() if line.strip()), "")
        return check(
            "hermes program", FAIL,
            f"`{program} --version` failed (exit {result.returncode})" + (f": {said[:200]}" if said else "."),
            "Run it yourself to see why.",
        )
    found = HERMES_VERSION_RE.search(result.stdout or "") or HERMES_VERSION_RE.search(result.stderr or "")
    if not found:
        return check(
            "hermes program", WARN, f"{program} runs, but its version could not be told from `--version`.",
            "Check it is Hermes v0.23 or newer (`hermes --version`).",
        )
    version = tuple(int(part) for part in found.groups())
    shown = found.group(0)
    wanted = "v" + ".".join(str(part) for part in MIN_HERMES)
    if version[:2] < MIN_HERMES:
        return check(
            "hermes program", FAIL, f"Hermes {shown} at {program} is too old: the dashboard needs {wanted} or newer.",
            "Update Hermes (`hermes update`).",
        )
    return check("hermes program", OK, f"Hermes {shown} at {program}")


def _nearest_existing(path: Path) -> Path:
    return next((parent for parent in (path, *path.parents) if parent.exists()), Path(path.anchor or "."))


def check_data_folder() -> dict:
    path = app_settings.data_dir()
    if path.exists():
        if not path.is_dir():
            return check(
                "data folder", FAIL, f"{path} is a file, not a folder.",
                f"Move it away, or set {app_settings.DATA_DIR_ENV} to another folder.",
            )
        if os.access(path, os.W_OK | os.X_OK):
            return check("data folder", OK, f"Data folder: {path}")
        return check(
            "data folder", FAIL, f"{path} can't be written by this user.",
            f"Give this user write access to {path}, or set {app_settings.DATA_DIR_ENV} to another folder.",
        )
    parent = _nearest_existing(path)
    if parent.is_dir() and os.access(parent, os.W_OK | os.X_OK):
        return check("data folder", OK, f"Data folder: {path} (the dashboard makes it when it first needs it)")
    return check(
        "data folder", FAIL, f"{path} doesn't exist, and can't be made: {parent} can't be written by this user.",
        f"Make {path} yourself, or set {app_settings.DATA_DIR_ENV} to a folder this user can write.",
    )


def _agents_file() -> Path:
    return app_settings.data_dir() / "agents.json"


def _mirror_ids() -> set[str]:
    """The ids agents.json gives its mirrors (app/agents.py, which can't be
    imported here: it imports app.config). None for a file that isn't there
    or can't be used."""
    try:
        data = json.loads(_agents_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return set()
    mirrors = data.get("mirrors") if isinstance(data, dict) else None
    if not isinstance(mirrors, list):
        return set()
    return {entry["id"] for entry in mirrors if isinstance(entry, dict) and isinstance(entry.get("id"), str)}


def check_agent_ids(settings: app_settings.Settings) -> list[dict]:
    """A warning when a mirror has the local agent's id, and for each with one
    of the Board's own; nothing to say otherwise."""
    mirror_ids = _mirror_ids()
    local = [check(
        "agents", WARN,
        f"The mirror {settings.agent.id} in {_agents_file()} has the local agent's id, so the pages leave it out.",
        f"Change agent.id in {app_settings.settings_path()} or the mirror's id.",
    )] if settings.agent.id in mirror_ids else []
    reserved = [check(
        "agents", WARN,
        f'The mirror "{mirror_id}" in {_agents_file()} has one of the Board\'s own ids, so the pages leave it out.',
        # First: a page that is open pulls a copy under the new id as soon as the file names it.
        f"Give it another id. To keep its copy, rename {app_settings.data_dir() / 'agents' / mirror_id} to the new id "
        "first, then change the id in the file.",
    ) for mirror_id in sorted(mirror_ids & app_settings.RESERVED_AGENT_IDS)]
    return local + reserved


def _board_agent_ids(timeout: float) -> set[str]:
    """Every agent id the cards still on the Board are for, claimed by or
    linked to a chat of. None for a store that isn't there or has no cards,
    or that a writer holds for longer than *timeout* seconds."""
    path = app_settings.data_dir() / "dashboard.db"
    try:
        if not path.is_file():  # raises on Python 3.11 when the folder can't be searched
            return set()
        # The dashboard's own store has no WAL: read-only makes no file beside it
        # and, unlike immutable, never reads it in the middle of a write.
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=timeout)
        try:
            rows = conn.execute(
                "SELECT for_agent, claimed_by, session_agent FROM board_cards WHERE archived_at IS NULL"
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return set()
    return {agent_id for row in rows for agent_id in row if agent_id and isinstance(agent_id, str)}


def check_board_ids(settings: app_settings.Settings, timeout: float = 3) -> list[dict]:
    """A warning when Board cards name an agent nothing lists, as they do
    after agent.id was changed; nothing to say otherwise."""
    unknown = sorted(_board_agent_ids(timeout) - {settings.agent.id} - _mirror_ids() - BOARD_FIXED_IDS)
    if not unknown:
        return []
    one = len(unknown) == 1
    return [check(
        "board", WARN,
        f"Board cards name {'an agent' if one else 'agents'} this dashboard doesn't know: {', '.join(unknown)}.",
        f"Set agent.id back to {unknown[0] if one else 'the right one of them'} in {app_settings.settings_path()} "
        "if this dashboard used to be that agent.",
    )]


def answers_healthz(host: str, port: int, timeout: float = HEALTHZ_TIMEOUT_S) -> bool:
    """Whether a dashboard answers /healthz at (host, port)."""
    address = LOCAL_ADDRESS_FOR.get(host, host)
    netloc = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
    # No proxy: the address is this machine's own.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{netloc}/healthz", timeout=timeout) as response:
            return response.status == 200 and json.loads(response.read(1000)).get("ok") is True
    except (OSError, ValueError, AttributeError):
        return False


def check_address(settings: app_settings.Settings, bind: Callable = serve.try_bind,
                  healthz: Callable = answers_healthz) -> dict:
    host, port = settings.server.host, settings.server.port
    where = f"{host} port {port}"
    path = app_settings.settings_path()
    error = bind(host, port)
    if error is None:
        return check("address", OK, f"Can listen on {where}")
    if isinstance(error, socket.gaierror):
        return check("address", FAIL, f"Can't find the address {host}.", f"Set server.host in {path}.")
    if error.errno == errno.EADDRINUSE:
        if healthz(host, port):
            return check("address", OK, f"The dashboard is already running on {where}.")
        return check(
            "address", FAIL, f"Port {port} on {host} is in use by another program.",
            f"Stop that program, or set server.port in {path}.",
        )
    if error.errno == errno.EADDRNOTAVAIL:
        return check(
            "address", FAIL,
            f"The address {host} is not on this machine right now (serve waits up to {DEFAULT_WAIT_S} seconds for it).",
            f"Start the network it belongs to (a VPN such as Tailscale), or set server.host in {path}.",
        )
    return check(
        "address", FAIL, f"Can't listen on {where}: {error.strerror or error}.", f"Check server.host in {path}.",
    )


def check_access(settings: app_settings.Settings) -> dict:
    host = settings.server.host
    if serve.is_loopback(host):
        return check("access", OK, f"Listens on {host}: this machine only.")
    if settings.server.trusted_network:
        return check("access", OK, f"Listens on {host}, a network the settings call trusted.")
    return check(
        "access", WARN,
        f"Listens on {host}, beyond this machine, with no sign-in: anyone who can reach it can use the dashboard.",
        f"If only you can reach it, set server.trusted_network: true in {app_settings.settings_path()}; "
        f"else set server.host to 127.0.0.1.",
    )


def check_files(root: Path = REPO_ROOT) -> dict:
    lacking = [name for name in ("templates", "static") if not (root / name).is_dir()]
    if lacking:
        return check(
            "files", FAIL, f"{' and '.join(name + '/' for name in lacking)} missing from {root}.",
            "This checkout is incomplete: download the dashboard again.",
        )
    return check("files", OK, f"templates/ and static/ are in {root}")


def run_checks() -> list[dict]:
    # Read now, not the once-per-process copy: doctor shows the file as it is.
    settings = app_settings.load()
    return [
        check_python(),
        *check_settings(settings),
        check_hermes_home(),
        check_state_db(),
        check_hermes_program(settings),
        check_data_folder(),
        *check_agent_ids(settings),
        *check_board_ids(settings),
        check_address(settings),
        check_access(settings),
        check_files(),
    ]


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def report_text(checks: list[dict]) -> str:
    width = max(len(item["name"]) for item in checks)
    lines = ["Dashboard doctor", ""]
    for item in checks:
        lines.append(f"  {item['status']:<5} {item['name']:<{width}}  {item['message']}")
        if item["fix"]:
            lines.append(f"        {'':<{width}}  Fix: {item['fix']}")
    warnings = sum(item["status"] == WARN for item in checks)
    failures = sum(item["status"] == FAIL for item in checks)
    lines += ["", f"{_plural(failures, 'failure')}, {_plural(warnings, 'warning')}."]
    return "\n".join(lines)


def main(as_json: bool = False) -> int:
    checks = run_checks()
    failed = any(item["status"] == FAIL for item in checks)
    if as_json:
        print(json.dumps({"ok": not failed, "checks": checks}, indent=2))
    else:
        print(report_text(checks))
    return 1 if failed else 0
