"""Keep each mirror agent's copy of its Hermes home up to date.

A mirror (app/agents.py) is another machine's Hermes, shown read-only from a
copy under the dashboard's data folder:

    agents/<id>/sync.json            how the last pull went
    agents/<id>/snapshots/000042/    one complete copy, shaped like ~/.hermes
    agents/<id>/home -> snapshots/000042

A pull runs agent_collector.py on the other machine over ssh (or on a local
folder, for tests and the fixture) and reads the tar it writes. Nothing from
the archive is trusted: each member must be a regular file with a name and
size this module expects, and the copy only replaces the last one, in one
rename of the `home` link, once the whole archive arrived and checked out.

Pages never wait on a pull: ensure_fresh() starts one on a thread when the
copy is due, and the page shows the copy it has.
"""
import contextlib
import errno
import fcntl
import io
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

from app import cache
from app.agent_context import Agent
from app.agents import UnknownAgent, get_agent, mirror_agents
from app.cli import state_schema
from app.config import DASHBOARD_DATA_DIR, HERMES_HOME
from app.services import agent_collector, chat_files, disk_space, mirror_config
from app.services.chat_redaction import redact_sensitive_text
from app.services.sessions_stats import humanize_ago

logger = logging.getLogger(__name__)

# Off in tests (tests/conftest.py): nothing starts a pull by itself there.
ENABLED = True
COLLECTOR = Path(__file__).with_name("agent_collector.py")
# A page that is open asks every few seconds; the copy is pulled again once
# it is this old, or this long after a pull that failed (a sleeping laptop).
SYNC_INTERVAL_S = 180
FAILURE_BACKOFF_S = 300
# Older than this, a copy is shown as stale rather than current.
STALE_AFTER_S = 900
# The other machine's `hermes cron list` and `hermes --version` are run this
# often at most, or when its cron jobs change.
CLI_REFRESH_S = 3600
CONNECT_TIMEOUT_S = 8
DEADLINE_S = 300
# The disk keeps this free whatever arrives: Hermes's state.db and the
# dashboard's own store are on it too. One reserve with the chat's uploads
# (disk_space), which every chunk a pull writes is measured against.
MIN_FREE_BYTES = disk_space.MIN_FREE_BYTES
NO_ROOM = "not enough free disk space for a new copy"
# A member is written this much at a time, each piece only once the disk has
# room for it.
WRITE_CHUNK_BYTES = 1024 * 1024
MAX_DB_BYTES = 1024 ** 3
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = MAX_DB_BYTES + 512 * 1024 * 1024
MAX_MEMBERS = 5000
ERROR_CHARS = 200
# What a pull makes, replaces and clears in the mirror's folder, and how the
# folder of its temporary copy is named.
MADE_HERE = frozenset(("incoming", "snapshots", "home", "home.next"))
SCRATCH_PREFIX = "hermes-mirror-pull-"

_SEGMENT = r"(?!\.{1,2}/)[^/\\\x00]{1,200}"
# name pattern -> the largest size a member with that name may have.
MEMBER_RULES = (
    (re.compile(r"state\.db"), MAX_DB_BYTES),
    (re.compile(r"config\.yaml"), MAX_TEXT_BYTES),
    (re.compile(r"memories/(MEMORY|USER)\.md"), MAX_TEXT_BYTES),
    (re.compile(rf"skills/(?:{_SEGMENT}/){{0,16}}SKILL\.md"), MAX_TEXT_BYTES),
    (re.compile(rf"cron/output/{_SEGMENT}/{_SEGMENT}\.md"), 0),
    (re.compile(r"cron_list\.txt"), MAX_TEXT_BYTES),
    (re.compile(r"version\.txt"), MAX_TEXT_BYTES),
    (re.compile(r"env_keys\.json"), MAX_TEXT_BYTES),
    (re.compile(r"manifest\.json"), MAX_TEXT_BYTES),
)
# Read into memory and written out again in this module's own words.
IN_MEMORY = frozenset(("config.yaml", "env_keys.json", "manifest.json"))
# What the other machine's `hermes` printed, a failed cron script's own output
# in it: written once no secret known here is left in it (_redacted), also when
# it is kept from an older copy (_redact_kept).
PRINTED = frozenset(("cron_list.txt", "version.txt"))
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FINGERPRINT = re.compile(r"v\d+:[a-z0-9:]{1,120}")
# What each part of the collection is in the copy: a file, or a folder.
PART_PATHS = {
    "state.db": "state.db",
    "config.yaml": "config.yaml",
    "memories": "memories",
    "skills": "skills",
    "cron_output": "cron/output",
    "cron_list": "cron_list.txt",
    "version": "version.txt",
    "env_keys": "env_keys.json",
}
CLI_PARTS = ("cron_list", "version")

_lock = threading.Lock()
_running: set[str] = set()


class SyncError(RuntimeError):
    """A pull that failed: the copy the mirror had stays."""


class NoRoom(SyncError):
    """The disk has no room for the copy: no other host would change that."""


class NoDatabase(SyncError):
    """What was sent has no session database to read, and no last copy has one."""


def _no_room_error() -> OSError:
    return OSError(errno.ENOSPC, "no room on the disk over its reserve")


def _room_for(path: Path, size: int) -> bool:
    """Whether *size* bytes fit on *path*'s disk over the reserve and the
    room promised to unfinished chat uploads. Call under disk_space.space_lock."""
    return disk_space.room_for(path, size, chat_files.promised_bytes(path))


# --- state ------------------------------------------------------------------

def _root(agent: Agent) -> Path:
    return agent.home.parent


def read_state(agent: Agent) -> dict:
    try:
        state = json.loads((_root(agent) / "sync.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_private(path: Path, text: str) -> None:
    """Text for this user only, as _write_member leaves the files it takes."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
        out.write(text)


def _write_state(agent: Agent, state: dict) -> None:
    root = _root(agent)
    root.mkdir(parents=True, exist_ok=True)
    temp = root / "sync.json.next"
    _write_private(temp, json.dumps(state, indent=1))
    os.replace(temp, root / "sync.json")


def sync_status(agent: Agent) -> dict:
    """How current the mirror's copy is, for the pages:
    never (no copy yet), offline (the last pull failed: the copy shown is the
    last one that worked), stale (older than STALE_AFTER_S, or not from where
    the agent is now: its entry in agents.json was changed since), or synced."""
    state = read_state(agent)
    synced_at = state.get("synced_at")
    # The copy's database can be an older one than the rest of it. A
    # sync.json from before its time was kept has the copy's.
    db_synced_at = state.get("db_synced_at") or synced_at
    part_errors = state.get("part_errors") or {}
    # A sync.json that doesn't say where its copy came from is taken for the agent's own.
    from_elsewhere = bool(state.get("source")) and not _same_source(agent, state)
    if not synced_at:
        kind = "never"
    elif state.get("error"):
        kind = "offline"
    elif from_elsewhere or time.time() - synced_at > STALE_AFTER_S:
        kind = "stale"
    else:
        kind = "synced"
    return {
        "state": kind,
        "running": agent.id in _running,
        "synced_at": synced_at,
        "synced_ago": humanize_ago(synced_at) if synced_at else None,
        "db_synced_ago": humanize_ago(db_synced_at) if db_synced_at else None,
        "db_error": part_errors.get("state.db"),
        "collected_at": state.get("collected_at"),
        "cron_listed_at": state.get("cron_listed_at"),
        "finished_at": state.get("attempted_at"),
        "duration_s": state.get("duration_s"),
        "host": state.get("host"),
        "error": state.get("error"),
        "part_errors": part_errors,
        # Those of them the copy has all the same: from an earlier one, as
        # what was sent of a part that failed is never kept (_publish).
        "parts_kept": [part for part in part_errors if (agent.home / PART_PATHS.get(part, part)).exists()],
    }


# --- when to pull -----------------------------------------------------------

def ensure_fresh(agent: Agent) -> None:
    """Start a pull on a thread when the mirror's copy is due. Never waits."""
    if not ENABLED or not agent.is_mirror:
        return
    state = read_state(agent)
    wait = FAILURE_BACKOFF_S if state.get("error") else SYNC_INTERVAL_S
    if time.time() - (state.get("attempted_at") or 0) >= wait:
        request_sync(agent)


def ensure_all_fresh() -> None:
    for agent in mirror_agents():
        ensure_fresh(agent)


def request_sync(agent: Agent, force: bool = False) -> bool:
    """Start a pull now unless one is running. With *force* (Sync now), the
    other machine sends everything again, changed or not."""
    with _lock:
        if agent.id in _running:
            return False
        _running.add(agent.id)
    try:
        _spawn(agent, force)
    except BaseException:
        with _lock:
            _running.discard(agent.id)
        raise
    return True


def _spawn(agent: Agent, force: bool) -> None:
    threading.Thread(
        target=_run_in_thread, args=(agent, force), name=f"agent-sync:{agent.id}", daemon=True,
    ).start()


def _run_in_thread(agent: Agent, force: bool) -> None:
    try:
        sync_agent(agent, force)
    except Exception:
        logger.exception("Syncing %s failed unexpectedly", agent.label)
    finally:
        with _lock:
            _running.discard(agent.id)


# --- the pull ---------------------------------------------------------------

def sync_agent(agent: Agent, force: bool = False) -> dict:
    """Pull the mirror's copy now and return the new sync state. A failure is
    recorded in the state (and the last copy kept), not raised."""
    root = _root(agent)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    with open(root / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return read_state(agent)  # another process is pulling it
        state, started = read_state(agent), time.time()
        try:
            state = _pull(agent, state, force)
            state["error"] = None
            logger.info("Synced %s in %.1fs", agent.label, time.time() - started)
        except SyncError as error:
            state["error"] = str(error)[:ERROR_CHARS]
            logger.warning("Couldn't sync %s: %s", agent.label, error)
        except Exception as error:
            # Recorded like any failure, so the next pull waits its turn
            # instead of every page load trying again.
            state["error"] = f"unexpected error: {error}"[:ERROR_CHARS]
            logger.exception("Syncing %s failed unexpectedly", agent.label)
        state["attempted_at"] = time.time()
        state["duration_s"] = round(state["attempted_at"] - started, 2)
        _write_state(agent, state)
    return state


def _source(agent: Agent) -> str:
    return f"local:{agent.source_dir}" if agent.source_dir else f"ssh:{agent.remote_home}"


def _came_from(agent: Agent, host: str, options: tuple[str, ...]) -> dict:
    """Where a copy pulled over *host* came from, as sync.json keeps it."""
    return {"source": _source(agent), "host": host, "host_options": list(options)}


def _same_source(agent: Agent, state: dict) -> bool:
    """Whether the copy *state* describes came from where *agent* is now. Over
    ssh the host it came over must still be one of the agent's, with the same
    options: another machine's Hermes home usually has the same path, and an
    option (HostName, a port, a login) can be all that names the machine."""
    if state.get("source") != _source(agent):
        return False
    # A sync.json from before the options were kept has none.
    came_over = (state.get("host"), state.get("host_options") or [])
    return bool(agent.source_dir) or came_over in [(host, list(options)) for host, options in agent.hosts]


def _check_still_set_up(agent: Agent, came_from: dict) -> None:
    """Refuse a pull whose agent was taken out of agents.json, or pointed at
    another machine, while it ran."""
    try:
        now = get_agent(agent.id)
    except UnknownAgent:
        now = None
    if now is None or not _same_source(now, came_from):
        raise SyncError("this agent's entry in agents.json changed during the copy")


def _collector_args(agent: Agent, state: dict, force: bool) -> list[str]:
    home = str(agent.source_dir) if agent.source_dir else agent.remote_home
    args = ["--home", home]
    if agent.remote_hermes:
        args += ["--hermes", agent.remote_hermes]
    if force or not _same_source(agent, state):
        return args
    if state.get("db_fingerprint") and (agent.home / "state.db").is_file():
        args += ["--have-db", state["db_fingerprint"]]
    if state.get("cli_fingerprint") and time.time() - (state.get("cli_at") or 0) < CLI_REFRESH_S:
        args += ["--have-cli", state["cli_fingerprint"]]
    return args


def ssh_command(agent: Agent, host: str, options: tuple[str, ...], args: list[str]) -> list[str]:
    """The collector, read from stdin by the other machine's Python. One
    remote word per argument (shlex.quote): the remote shell splits nothing."""
    remote = " ".join(shlex.quote(part) for part in (agent.remote_python, "-", *args))
    return [
        "ssh", "-T", "-C", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT_S}",
        # A laptop that sleeps mid-transfer: give up rather than hang.
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
        # "--": ssh reads nothing after it as an option, whatever the host
        # or the command starts with.
        *options, "--", host, remote,
    ]


def _attempts(agent: Agent, args: list[str]) -> list[tuple[str, list[str], bool]]:
    """(name, command, collector on stdin) for each way to reach the agent."""
    if agent.source_dir:
        return [("local folder", [sys.executable, "-I", str(COLLECTOR), *args], False)]
    return [(host, ssh_command(agent, host, options, args), True) for host, options in agent.hosts]


def _source_home(agent: Agent) -> Path:
    """The local folder a mirror copies, as the collector finds it: its "~"
    is this user's home."""
    return Path(os.path.expanduser(agent.source_dir))


def _check_apart(agent: Agent) -> None:
    """Refuse a local folder inside what a pull clears of the mirror's own."""
    try:
        inside = _source_home(agent).resolve().relative_to(_root(agent).resolve()).parts[:1]
    except ValueError:
        return
    if inside and (inside[0] in MADE_HERE or inside[0].startswith(SCRATCH_PREFIX)):
        raise SyncError(f"its source_dir is inside the folder of its own copies ({_root(agent) / inside[0]}): "
                        "move that Hermes home elsewhere")


def _source_size(home: Path) -> int | None:
    """What the source's state.db holds with its log, None when that can't be
    told: a file that is there and can't be looked at isn't an empty one."""
    database = os.path.realpath(home / "state.db")
    size = 0
    for path in (database, database + "-wal"):
        try:
            size += os.stat(path).st_size
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return size


def _temp_floor(temp: Path, root: Path) -> int:
    """What the temp folder's disk keeps free: the reserve when Hermes or the
    dashboard writes to it too, else what the collector leaves on another
    machine's."""
    ours = any(disk_space.same_disk(temp, kept) for kept in (root, DASHBOARD_DATA_DIR, HERMES_HOME))
    return MIN_FREE_BYTES if ours else agent_collector.MIN_FREE_BYTES


@contextlib.contextmanager
def _scratch(agent: Agent):
    """A new folder where a pull of a local folder has the collector make its
    temporary copy of the database, with room held on its disk for that copy
    and all that making it takes (disk_space.hold): uploads and other pulls
    leave that alone until the copy is made (_receive lets go of it). Gives
    the folder and the bytes held, which are all the collector may take.

    It is beside the copy it becomes, or in the temp folder when that has
    more room and the mirror's disk not enough: what arrives is a third of
    what making it takes."""
    size = _source_size(_source_home(agent))
    # Twice its size at most: it has part of the tables, its indexes made
    # anew. And three times that while it is rebuilt (agent_collector).
    copy = MAX_DB_BYTES if size is None else min(MAX_DB_BYTES, 2 * size + WRITE_CHUNK_BYTES)
    most = 3 * copy
    beside, temp = _root(agent), Path(tempfile.gettempdir())

    def spare(folder: Path, floor: int = MIN_FREE_BYTES) -> int:
        return disk_space.spare(folder, chat_files.promised_bytes(folder), floor)

    # What a dashboard that was stopped in the middle of a pull left there.
    for left in beside.glob(SCRATCH_PREFIX + "*"):
        shutil.rmtree(left, ignore_errors=True)
    with disk_space.space_lock:
        room, place = spare(beside), beside
        if room < most and (more := spare(temp, _temp_floor(temp, beside))) > room:
            room, place = more, temp
        room = max(0, min(most, room))
        folder = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=place))
        disk_space.hold(folder, room)
    try:
        yield folder, room
    finally:
        _let_go(folder)
        shutil.rmtree(folder, ignore_errors=True)


def _let_go(scratch: Path) -> None:
    """Hold no room for it any more, if any was held."""
    with disk_space.space_lock:
        disk_space.release(scratch)


def _pull(agent: Agent, state: dict, force: bool) -> dict:
    root = _root(agent)
    with disk_space.space_lock:
        if not _room_for(root, 0):
            raise NoRoom(NO_ROOM)
    args = _collector_args(agent, state, force)
    if agent.source_dir:
        _check_apart(agent)  # before anything there is cleared
    try:
        if not agent.source_dir:
            return _pull_from(agent, state, args)
        with _scratch(agent) as (scratch, room):
            return _pull_from(agent, state, [*args, "--scratch", str(scratch), "--room", str(room)], scratch)
    finally:
        shutil.rmtree(root / "incoming", ignore_errors=True)


def _pull_from(agent: Agent, state: dict, args: list[str], scratch: Path | None = None) -> dict:
    root = _root(agent)
    errors = []
    for number, (name, command, on_stdin) in enumerate(_attempts(agent, args)):
        incoming = root / "incoming"
        shutil.rmtree(incoming, ignore_errors=True)
        incoming.mkdir(mode=0o700)
        try:
            manifest, texts = _receive(command, on_stdin, incoming, scratch)
        except NoRoom:
            raise
        except SyncError as error:
            errors.append(f"{name}: {error}" if len(agent.hosts) > 1 else str(error))
            continue
        options = () if agent.source_dir else agent.hosts[number][1]
        try:
            return _publish(agent, state, incoming, manifest, texts, _came_from(agent, name, options))
        except NoDatabase as error:
            # Nothing was put in place: another way to it may do better.
            errors.append(f"{name}: {error}" if len(agent.hosts) > 1 else str(error))
    raise SyncError("; ".join(errors) or "no way to reach the agent is set up")


def _receive(command: list[str], on_stdin: bool, incoming: Path,
             scratch: Path | None = None) -> tuple[dict, dict[str, bytes]]:
    """Run the collector and take its archive into *incoming*. Returns the
    manifest and the members kept in memory (IN_MEMORY). The room held for a
    local folder's temporary copy is let go of once the archive begins: the
    database goes first, so its copy is made then, and the disk itself shows
    what it takes."""
    # SQLite rebuilds the copy in a temp file of its own: there too.
    env = {**os.environ, "SQLITE_TMPDIR": str(scratch)} if scratch else None
    begun = (lambda: _let_go(scratch)) if scratch else (lambda: None)
    with tempfile.TemporaryFile() as errors:
        stdin = open(COLLECTOR, "rb") if on_stdin else subprocess.DEVNULL
        try:
            process = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=errors, env=env)
        except OSError as error:
            raise SyncError(f"could not start {command[0]}: {error.strerror or error}") from error
        finally:
            if on_stdin:
                stdin.close()
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            process.kill()

        timer = threading.Timer(DEADLINE_S, stop)
        timer.start()
        stopped = False
        try:
            try:
                received = _extract(process.stdout, incoming, begun)
                # The padding after the archive's end mark: a collector cut
                # off while writing it would exit with an error of its own.
                process.stdout.read(2 * tarfile.RECORDSIZE)
            except (tarfile.TarError, OSError, EOFError, ValueError) as error:
                received = error
            process.stdout.close()
            if isinstance(received, Exception):
                # An ssh that could not connect ends by itself and says why;
                # one still sending an archive we refused is stopped.
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    stopped = True
                    process.kill()
            code = process.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            raise SyncError(f"timed out after {DEADLINE_S}s")
        if isinstance(received, OSError) and received.errno == errno.ENOSPC:
            # The disk had no room for what was sent: that, not what the
            # collector said once its output was cut off.
            raise NoRoom(NO_ROOM) from received
        if code != 0 and not stopped:
            errors.seek(0)
            said = errors.read().decode("utf-8", errors="replace").strip().splitlines()
            why = redact_sensitive_text(said[-1])[:ERROR_CHARS] if said else f"the collector exited with {code}"
            raise SyncError(why)
        if isinstance(received, Exception):
            raise SyncError(f"the archive was not usable: {received}") from received
    return received


def _rule(name: str) -> int | None:
    """The size limit for a member named *name*, None for a name no rule allows."""
    if posixpath.normpath(name) != name or name.startswith("/"):
        return None
    return next((limit for pattern, limit in MEMBER_RULES if pattern.fullmatch(name)), None)


def _extract(stream, incoming: Path, begun=lambda: None) -> tuple[dict, dict[str, bytes]]:
    """Read the archive member by member. Only regular files with an allowed
    name and size are taken, none twice, and the manifest must come last and
    list exactly what arrived. Raises ValueError for anything else. `begun` is
    called when the first member arrives."""
    names, texts, total, manifest = [], {}, 0, None
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        begun()  # opening it read the first member's header
        for member in archive:
            if manifest is not None:
                raise ValueError("a member follows the manifest")
            name = member.name
            limit = _rule(name) if member.isreg() else None
            if limit is None:
                raise ValueError(f"unexpected member {name[:80]!r}")
            if name in names or len(names) >= MAX_MEMBERS:
                raise ValueError(f"duplicate or too many members ({name[:80]!r})")
            if member.size > limit:
                raise ValueError(f"{name[:80]!r} is larger than allowed")
            total += member.size
            if total > MAX_TOTAL_BYTES:
                raise ValueError("the archive is larger than allowed")
            source = archive.extractfile(member)
            if name in PRINTED:
                source, member = _redacted(source, member)
            if name in IN_MEMORY:
                data = _read_whole(source, member)
                if name == "manifest.json":
                    try:
                        manifest = json.loads(data)
                    except RecursionError as error:
                        raise ValueError("the manifest is nested too deeply") from error
                else:
                    texts[name] = data
            else:
                _write_member(incoming / name, source, member)
            names.append(name)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("parts"), dict):
        raise ValueError("the archive has no manifest: it was cut short")
    listed = manifest.get("members") or []
    if not isinstance(listed, list) or not all(isinstance(name, str) for name in listed):
        raise ValueError("the manifest doesn't list its members by name")
    if sorted(listed) != sorted(name for name in names if name != "manifest.json"):
        raise ValueError("the archive doesn't match its manifest")
    return manifest, texts


def _read_whole(source, member: tarfile.TarInfo) -> bytes:
    data = source.read(member.size + 1)
    if len(data) != member.size:
        raise ValueError(f"{member.name!r} is cut short")
    return data


def _redacted(source, member: tarfile.TarInfo) -> tuple[io.BytesIO, tarfile.TarInfo]:
    """A member the other machine's `hermes` printed, as it may be written:
    the collector replaced the secrets it knows there, and the dashboard's
    own redactor knows others."""
    text = _read_whole(source, member).decode("utf-8", errors="replace")
    data = agent_collector.scrub_printed(text, redact_sensitive_text).encode("utf-8")
    redacted = tarfile.TarInfo(member.name)
    redacted.size, redacted.mtime = len(data), member.mtime
    return io.BytesIO(data), redacted


def _redact_kept(path: Path) -> None:
    """Redact a job list or version that the new copy keeps from the last one:
    an older version may have written it with a secret in it. The last copy's
    own file, which *path* is a link to, stays as it is for a request that is
    reading it."""
    text = path.read_bytes().decode("utf-8", errors="replace")
    redacted = agent_collector.scrub_printed(
        text, lambda printed: redact_sensitive_text(agent_collector.scrub_text(printed)))
    if redacted == text:
        return
    mtime = path.stat().st_mtime
    path.unlink()
    _write_private(path, redacted)
    os.utime(path, (mtime, mtime))


def _write_member(dest: Path, source, member: tarfile.TarInfo) -> None:
    """Write a member to *dest*, a chunk at a time. Each chunk is measured
    and written under the disk's lock, as the chat's uploads are, so pulls
    of several mirrors at once and uploads all stop at the reserve: OSError
    ENOSPC when a chunk would cross it (_receive fails the pull, and the
    incoming folder goes with it)."""
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    written = 0
    with open(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        while chunk := source.read(WRITE_CHUNK_BYTES):
            written += len(chunk)
            if written > member.size:
                raise ValueError(f"{member.name!r} is longer than it says")
            with disk_space.space_lock:
                if not _room_for(dest.parent, len(chunk)):
                    raise _no_room_error()
                out.write(chunk)
                out.flush()
    if written != member.size:
        raise ValueError(f"{member.name!r} is cut short")
    # The other machine's time of change (Activity lists changes by it),
    # never one in the future.
    mtime = min(max(0, member.mtime), time.time())
    os.utime(dest, (mtime, mtime))


# --- putting the new copy in place ------------------------------------------

def _check_db(path: Path) -> None:
    try:
        with closing(sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise ValueError("it failed SQLite's integrity check")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
                raise ValueError("it has no sessions table")
            if str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                raise ValueError("it is in write-ahead mode")
            # A page that reads it fails without these: the last copy does better.
            columns = {table: {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                       for table in state_schema.NEEDED}
            for table, lacking in state_schema.missing(columns, state_schema.NEEDED).items():
                if not columns[table]:
                    raise ValueError(f"it has no {table} table")
                raise ValueError(f"its {table} table has no {', '.join(lacking)}")
    except sqlite3.Error as error:
        raise ValueError(str(error)) from error


def _fingerprint(value) -> str:
    """A fingerprint the collector named, to hand back to it next time
    (--have-db, --have-cli), or "" for anything that isn't one: it goes on a
    command line, where a leading "-" would read as an option."""
    return value if isinstance(value, str) and FINGERPRINT.fullmatch(value) else ""


def _env_keys(data: bytes) -> str:
    names = json.loads(data)
    if not isinstance(names, list) or not all(isinstance(name, str) and ENV_KEY.fullmatch(name) for name in names):
        raise ValueError("not a list of key names")
    return json.dumps(sorted(set(names)))


def _carry_over(previous: Path | None, incoming: Path, relative: str) -> bool:
    """Put the last copy's file or folder at *relative* in the new one, as
    hard links (same data, same times), in place of whatever was sent for it.
    False when the last copy has none: the new one then has none either."""
    dest = incoming / relative
    if dest.is_dir():
        shutil.rmtree(dest)
    else:
        dest.unlink(missing_ok=True)
    source = previous / relative if previous else None
    if source is None or not source.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if source.is_dir():
        shutil.copytree(source, dest, copy_function=os.link)
    else:
        os.link(source, dest)
    return True


def _publish(agent: Agent, state: dict, incoming: Path, manifest: dict, texts: dict[str, bytes],
             came_from: dict) -> dict:
    """Finish the copy in *incoming* (what was sent, plus what the last copy
    keeps for parts that were unchanged or failed) and make it the mirror."""
    root = _root(agent)
    previous = agent.home.resolve() if agent.home.exists() else None
    # Nothing of another machine's copy goes into this one's.
    last = state if _same_source(agent, state) else {}
    lender = previous if last else None
    # A part's error can quote what the other machine printed, or a line of
    # its config.yaml: kept, and shown, less any secret in it.
    parts = {name: redact_sensitive_text(manifest["parts"].get(name)) or "missing" for name in PART_PATHS}
    part_errors = {}

    def failed(part: str, why: str) -> None:
        parts[part] = f"error: {redact_sensitive_text(why)}"[:ERROR_CHARS]

    if parts["config.yaml"] == "ok":
        try:
            projected = mirror_config.project_config(texts["config.yaml"].decode("utf-8", errors="replace"))
            _write_private(incoming / "config.yaml", projected)
        except (KeyError, ValueError) as error:
            failed("config.yaml", str(error))
    if parts["env_keys"] == "ok":
        try:
            _write_private(incoming / "env_keys.json", _env_keys(texts["env_keys.json"]))
        except (KeyError, ValueError) as error:
            failed("env_keys", str(error))
    if parts["state.db"] == "ok":
        try:
            _check_db(incoming / "state.db")
        except (OSError, ValueError) as error:
            failed("state.db", f"the copied database was not usable: {error}")
            # What looking at a write-ahead database left beside it.
            for stray in ("state.db-wal", "state.db-shm"):
                (incoming / stray).unlink(missing_ok=True)
    for part, relative in PART_PATHS.items():
        status = parts[part]
        if status == "ok":
            continue
        # Whatever was sent for a part its sender doesn't call whole is not
        # kept: it was never checked (a database), or isn't all of it.
        carried = _carry_over(lender if status != "missing" else None, incoming, relative)
        if carried and relative in PRINTED:
            _redact_kept(incoming / relative)
        if status == "missing":
            continue
        if status != "unchanged":
            part_errors[part] = status.removeprefix("error: ")
        elif not carried and part not in CLI_PARTS:
            part_errors[part] = "nothing to carry over"
    if not (incoming / "state.db").is_file():
        raise NoDatabase(part_errors.get("state.db") or "the agent has no session database")

    _check_still_set_up(agent, came_from)
    # One past the copy in use as well as the last one recorded: with a
    # sync.json that was lost or is behind, the number recorded is the copy
    # being read, which must stay until the new one is in place.
    in_use = int(previous.name) if previous and previous.name.isdecimal() else 0
    number = max(int(state.get("snapshot") or 0), in_use) + 1
    snapshots = root / "snapshots"
    snapshots.mkdir(exist_ok=True, mode=0o700)
    target = snapshots / f"{number:06d}"
    shutil.rmtree(target, ignore_errors=True)
    os.replace(incoming, target)
    if agent.home.is_dir() and not agent.home.is_symlink():
        # A copy put there as a plain folder: keep it as a snapshot once.
        os.replace(agent.home, snapshots / f"{number - 1:06d}-folder")
    link = root / "home.next"
    link.unlink(missing_ok=True)
    os.symlink(Path("snapshots") / target.name, link)
    os.replace(link, agent.home)
    cache.drop_scope(agent.id)
    # The copy before this one stays for a request that is still reading it.
    keep = {target.name, previous.name if previous else ""}
    for old in snapshots.iterdir():
        if old.name not in keep:
            shutil.rmtree(old, ignore_errors=True)

    now = time.time()
    collected_at = manifest.get("collected_at")
    db_error = "state.db" in part_errors
    cli_ran = any(parts[part] != "unchanged" for part in CLI_PARTS)
    cli_ok = all(parts[part] in ("ok", "unchanged") for part in CLI_PARTS)
    collected_at = collected_at if isinstance(collected_at, (int, float)) else None
    return {
        **state,
        "snapshot": number,
        "synced_at": now,
        # When the database it has was last known to be the agent's own.
        "db_synced_at": now if not db_error else last.get("db_synced_at") or last.get("synced_at"),
        "collected_at": collected_at,
        # When the job list the copy has was made. A sync.json from before
        # this was kept has the time the list was shown as of until now.
        "cron_listed_at": collected_at if parts["cron_list"] == "ok"
        else last.get("cron_listed_at", last.get("collected_at")),
        **came_from,
        # Sent again next time when this copy's database isn't the one named.
        "db_fingerprint": "" if db_error else _fingerprint(manifest.get("db_fingerprint")),
        # Asked again next time when either command failed or couldn't run.
        "cli_fingerprint": _fingerprint(manifest.get("cli_fingerprint")) if cli_ok else "",
        "cli_at": now if cli_ran else state.get("cli_at"),
        "parts": parts,
        "part_errors": part_errors,
    }
