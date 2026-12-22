"""Collect a read-only copy of a Hermes home for a dashboard on another machine.

Runs on the machine the agent lives on: app/services/agent_sync.py sends this
file over ssh on stdin (`python3 - --home ~/.hermes`), or runs it here for a
folder (tests, the fixture). Standard library only and Python 3.9 syntax, so
a Mac's own /usr/bin/python3 runs it, as does a Linux one (Arch's python).
Nothing here may import from app.

It writes a tar to stdout and nothing else there. It only reads the home; the
one file it writes is a temporary copy of the wanted state.db tables in the
temp folder, removed before it exits. Secrets stay behind: .env is read for
its key names only, and config.yaml is cut down to the blocks the dashboard
shows, with secret-named and secret-shaped values replaced.
"""
import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

VERSION = 2

# What the dashboard reads of state.db (app/db.py, services/sessions.py,
# cost.py, tasks.py). Not the search index, and not the gateway's routing or
# room tables, which nothing here shows and which may hold capability tokens.
WANTED_TABLES = ("sessions", "messages", "session_model_usage", "session_admissions", "state_meta")
# Only the rows read of the two bookkeeping tables: a cron run's admission,
# and a local chat's creation receipt. A table whose filter can't run (an
# older schema) is left out rather than copied whole.
ROW_FILTERS = {
    "session_admissions": "principal_id = 'cron-owner'",
    "state_meta": "key GLOB 'gateway.local_policy.v1:*'",
}
# The SQL function (registered on the copy's connection) each row's value of
# a column goes through as it is copied, where the value as stored must
# never reach the copy, not even for a moment: sessions.model_config carries
# the gateway's runtime settings, API keys and headers included. A value
# written and then overwritten could stay readable in the file's free pages.
SCRUB_JSON_FUNCTION = "hermes_os_scrub_json"
# A custom endpoint's URL may have credentials in its userinfo or its query.
SCRUB_URL_FUNCTION = "hermes_os_scrub_url"
SCRUBBED_COLUMNS = {
    ("sessions", "model_config"): SCRUB_JSON_FUNCTION,
    ("sessions", "billing_base_url"): SCRUB_URL_FUNCTION,
    ("session_model_usage", "billing_base_url"): SCRUB_URL_FUNCTION,
}
# The top-level config.yaml blocks the dashboard's cards read.
CONFIG_BLOCKS = frozenset((
    "model", "fallback_providers", "memory", "toolsets", "agent", "mcp_servers", "plugins", "platforms", "gateway",
))
# As app/services/skills.py EXCLUDED_DIRS: folders no skill scan enters.
EXCLUDED_SKILL_DIRS = frozenset((
    ".git", ".github", ".hub", ".archive", ".curator_backups", ".locks", ".hermes-dist",
    ".venv", "venv", "node_modules", "site-packages", "__pycache__",
    ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".curator_state",
))
MEMORY_FILES = ("MEMORY.md", "USER.md")
# The largest state.db the dashboard takes (agent_sync.MAX_DB_BYTES), and what
# stays free in the temp folder (RAM, on some machines) while it is copied.
MAX_DB_BYTES = 1024 ** 3
MIN_FREE_BYTES = 256 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_SKILLS = 2000
# As agent_sync.MEMBER_RULES takes them: folders between skills/ and a
# SKILL.md, and the characters of one name.
MAX_SKILL_DEPTH = 16
MAX_NAME_CHARS = 200
MAX_CRON_OUTPUTS = 400
CLI_TIMEOUT_S = 25
SET = "[set]"

_TOP_KEY = re.compile(r"^([A-Za-z_][\w-]*)\s*:")
_KEY_LINE = re.compile(r"^(\s*(?:-\s+)?)([\"']?)([^\s\"':#][^\"':]*)\2\s*:(.*)$")
_SECRET_KEY = re.compile(
    r"(?i)(?:^(?:env|headers|auth)$|(?:api[_-]?keys?|(?:^|[_-])keys?|tokens?|secrets?|passwords?|passwd|passphrase"
    r"|authorization|credentials?|private[_-]?key|bearer|cookies?)$)"
)
# Values that say nothing of a secret, kept as they are: a flag, nothing at
# all ("" is no credential), and a number under a key that counts tokens
# (max_tokens: 4096). Any other secret-named key's number may be its secret.
_PLAIN_SCALAR = re.compile(r"^(?:true|false|yes|no|on|off|null|~|\[\]|\{\}|\"\"|'')$", re.I)
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_COUNT_KEY = re.compile(r"(?i)tokens$")
# A key inside an inline mapping ({enabled: true, token: x}), and the plain
# or quoted value after it.
_FLOW_KEY = re.compile(r"[{\[,]\s*([\"']?)([^\s\"':,{}\[\]][^\"':,{}\[\]]*)\1\s*:\s*")
_FLOW_VALUE = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'|[^,{}\[\]\"']*")
_SECRET_SHAPES = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
)
# Everything before the host: user:password, a token alone, a password
# with an @ in it.
_URL_USERINFO = re.compile(r"(://)[^/\s]*@")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_OFF_VALUES = frozenset(("false", "no", "off", "0"))


# --- state.db ---------------------------------------------------------------

def db_fingerprint(home):
    """What changes whenever state.db does: the size and mtime of the file
    and of its write-ahead log. "" when there is no database. An empty log
    counts as none: it holds no change, and SQLite leaves one behind when
    this collector is the first to open a write-ahead database."""
    parts = []
    for name in ("state.db", "state.db-wal"):
        try:
            stat = os.stat(os.path.join(str(home), name))
        except OSError:
            if name == "state.db":
                return ""
            stat = None
        logged = stat is not None and (stat.st_size or name == "state.db")
        parts.append("%d:%d" % (stat.st_size, stat.st_mtime_ns) if logged else "0:0")
    return "v%d:%s" % (VERSION, ":".join(parts))


def _scrub_json(value):
    """A JSON value with secret-named members and secret-shaped strings
    replaced (sessions.model_config carries the gateway's runtime settings)."""
    if isinstance(value, dict):
        return {
            key: (SET if _SECRET_KEY.search(str(key)) and value[key] not in (None, "", [], {}) else _scrub_json(value[key]))
            for key in value
        }
    if isinstance(value, list):
        return [_scrub_json(item) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def _scrubbed_json(value):
    """A column value as the copy has it: its JSON with secrets replaced, or
    NULL for one that isn't JSON (it can't be searched for secrets, so none
    of it is copied) or that can't be scrubbed. Run by SQLite for each row:
    an error raised here would fail the whole copy."""
    if value is None:
        return None
    try:
        return json.dumps(_scrub_json(json.loads(value)))
    except Exception:
        return None


def _scrubbed_url(value):
    """A URL column's value as the copy has it: scheme, host, port and path
    only. "" for one that can't be read as a URL, NULL for NULL. Run by
    SQLite for each row, as _scrubbed_json is."""
    if value is None:
        return None
    try:
        url = urlsplit(value)
        url.port  # raises for one that is no number
        if not url.hostname:
            return ""
        if "@" in url.path.lstrip("/").split("/")[0]:
            return ""  # user:12/ss@host: a password with a "/" in it, read as a port and a path
        return scrub_text(urlunsplit((url.scheme, url.netloc.rpartition("@")[2], url.path, "", "")))
    except Exception:
        return ""


def _register_scrubbers(con):
    for name, function in ((SCRUB_JSON_FUNCTION, _scrubbed_json), (SCRUB_URL_FUNCTION, _scrubbed_url)):
        try:
            con.create_function(name, 1, function, deterministic=True)
        except (TypeError, sqlite3.NotSupportedError):
            # No deterministic= before Python 3.8, nor in a SQLite before 3.8.3.
            con.create_function(name, 1, function)


def _quote(name):
    return '"%s"' % name.replace('"', '""')


def _stamp(path):
    stat = os.stat(str(path))
    return stat.st_size, stat.st_mtime_ns


def _is_write_ahead(path):
    """Whether the database file says it is kept with a write-ahead log
    (the read and write versions in its header are both 2)."""
    try:
        with open(str(path), "rb") as source:
            header = source.read(20)
    except OSError:
        return False
    return len(header) == 20 and header[18] == 2 and header[19] == 2


def _attach(con, source):
    """ATTACH the live state.db as src, read-only. Returns the file's size
    and mtime when it had to be opened as a file nothing writes, else None.

    Apple's SQLite (a Mac's /usr/bin/python3) can't open a write-ahead
    database read-only unless its -wal and -shm files are there, and they
    aren't while Hermes isn't running. With no log to read, all of it is in
    the database file, and `immutable` reads just that, taking no lock: the
    caller checks afterwards that nothing wrote to the file meanwhile."""
    uri = source.as_uri()
    log = str(source) + "-wal"
    has_log = os.path.exists(log) and os.path.getsize(log) > 0
    if not has_log and _is_write_ahead(source):
        # Nothing in a log (Hermes isn't running, or has just checkpointed):
        # the same reading, taken first. A plain read-only open of such a
        # database would leave a -shm and an empty -wal behind in the home.
        stamp = _stamp(source)
        con.execute("ATTACH DATABASE ? AS src", (uri + "?mode=ro&immutable=1",))
        return stamp
    try:
        con.execute("ATTACH DATABASE ? AS src", (uri + "?mode=ro",))
        return None
    except sqlite3.OperationalError:
        if has_log:
            raise  # commits only the log holds: the file alone would be an older state
        stamp = _stamp(source)
        con.execute("ATTACH DATABASE ? AS src", (uri + "?mode=ro&immutable=1",))
        return stamp


def _copy_budget(folder):
    """The bytes the copy made in *folder* may grow to. A third of the room
    there: rebuilding it (VACUUM) takes a second copy and a journal, each
    about its size."""
    return max(0, min(MAX_DB_BYTES, (shutil.disk_usage(str(folder)).free - MIN_FREE_BYTES) // 3))


def _is_full(error):
    """Whether SQLite says it ran out of room: of its budget, or the disk's."""
    return "is full" in str(error)


def snapshot_db(source, dest):
    """Copy the wanted tables of the live state.db into a new database at
    *dest*, as one read transaction sees them. The source is opened read-only
    and never written; the copy has no write-ahead log of its own.

    A column in SCRUBBED_COLUMNS is scrubbed as it is copied, so only the
    scrubbed value is ever written to *dest*. And the copy deletes securely
    (old bytes zeroed) and is rebuilt (VACUUM) once it is done, so no page of
    it keeps what it no longer holds, whatever this machine's SQLite does.

    A copy that would outgrow _copy_budget is given up on as it is written:
    the source's own size says little (its search index isn't copied)."""
    source = Path(source).resolve()
    budget = _copy_budget(Path(dest).resolve().parent)
    con = sqlite3.connect(Path(dest).resolve().as_uri(), uri=True, isolation_level=None, timeout=5)
    try:
        con.execute("PRAGMA main.secure_delete = ON")
        page_size = con.execute("PRAGMA main.page_size").fetchone()[0]
        con.execute("PRAGMA main.max_page_count = %d" % max(1, budget // page_size))  # 0 would set no limit
        _register_scrubbers(con)
        unlocked = _attach(con, source)
        con.execute("BEGIN")
        master = con.execute(
            "SELECT type, name, tbl_name, sql FROM src.sqlite_master WHERE sql IS NOT NULL"
        ).fetchall()
        tables = {name: sql for kind, name, _table, sql in master if kind == "table"}
        copied = []
        for table in WANTED_TABLES:
            if table not in tables:
                continue
            quoted = _quote(table)
            where = ROW_FILTERS.get(table)
            keyless = "CREATE TABLE main.%s AS SELECT * FROM src.%s WHERE 0" % (quoted, quoted)
            con.execute("SAVEPOINT one_table")
            try:
                try:
                    con.execute(tables[table])
                except sqlite3.Error:
                    con.execute(keyless)
                # Column by column, by name: a scrubbed one through its function.
                columns = [row[1] for row in con.execute("PRAGMA main.table_info(%s)" % quoted)]
                values = [
                    "%s(%s)" % (SCRUBBED_COLUMNS[table, column], _quote(column))
                    if (table, column) in SCRUBBED_COLUMNS else _quote(column)
                    for column in columns
                ]
                insert = "INSERT INTO main.%s (%s) SELECT %s FROM src.%s%s" % (
                    quoted, ", ".join(_quote(column) for column in columns), ", ".join(values), quoted,
                    " WHERE " + where if where else "",
                )
                try:
                    con.execute(insert)
                except sqlite3.IntegrityError:
                    if where:
                        raise
                    # Two usage rows whose key differed only in what was
                    # scrubbed from their URLs: the copy keeps both, without
                    # the key, and an index in its place.
                    con.execute("ROLLBACK TO one_table")
                    con.execute(keyless)
                    con.execute(insert)
                    if "session_id" in columns:
                        con.execute("CREATE INDEX main.%s ON %s (session_id)" % (
                            _quote("hermes_os_%s_session" % table), quoted))
            except sqlite3.Error as error:
                if not where or _is_full(error):
                    raise
                con.execute("ROLLBACK TO one_table")  # leave a table we can't filter out
            else:
                copied.append(table)
            con.execute("RELEASE one_table")
        for kind, _name, table, sql in master:
            if kind == "index" and table in copied:
                try:
                    con.execute(sql)
                except sqlite3.Error as error:
                    if _is_full(error):
                        raise
                    # else: an index is only speed
        con.execute("COMMIT")
        con.execute("DETACH DATABASE src")
        if unlocked is not None and unlocked != _stamp(source):
            raise sqlite3.OperationalError("state.db changed while it was copied")
        # Rebuilt from what it holds: no free page or freed cell of it is
        # left with anything else (a table left out, a SAVEPOINT rolled back).
        con.execute("VACUUM")
    except sqlite3.OperationalError as error:
        if not _is_full(error):
            raise
        raise RuntimeError("the copy of state.db would take more than the %d MB it may use of the temp folder"
                           % (budget // (1024 * 1024)))
    finally:
        con.close()


# --- config.yaml and .env ---------------------------------------------------

def scrub_text(text):
    for shape in _SECRET_SHAPES:
        text = shape.sub(SET, text)
    return _URL_USERINFO.sub(r"\1" + SET + "@", text)


def _says_nothing(key, value):
    """Whether a secret-named key's plain value is one to keep as it is."""
    return bool(_PLAIN_SCALAR.match(value) or (_NUMBER.match(value) and _COUNT_KEY.search(key)))


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _scrub_flow(text):
    """A line with the value of each secret-named key in its inline mappings
    ({enabled: true, token: x}) replaced. None when such a value isn't a
    plain or quoted one that ends on the line (it is nested, or runs on):
    the caller then drops all the line's own key holds."""
    done, pos = [], 0
    for key in _FLOW_KEY.finditer(text):
        if key.start() < pos or not _SECRET_KEY.search(key.group(2).strip()):
            continue
        value = _FLOW_VALUE.match(text, key.end())
        if text[value.end():].lstrip()[:1] not in (",", "}", "]"):
            return None
        if not _says_nothing(key.group(2).strip(), value.group().strip()):
            done.append(text[pos:key.end()] + json.dumps(SET))
            pos = value.end()
    return "".join(done) + text[pos:]


def scrub_config(text):
    """config.yaml cut down, line by line (no YAML parser on this side): the
    top-level blocks in CONFIG_BLOCKS only, no comments, mcp_servers as its
    server names, a secret-named key's value (and anything nested under it)
    replaced, in an inline mapping too, and secret-shaped text replaced
    wherever it stands. The dashboard then keeps only the settings it names
    (mirror_config.py)."""
    kept, block, skip_deeper_than, mcp_indent = [], None, None, None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _indent(line)
        if indent == 0 and not stripped.startswith("- "):
            top = _TOP_KEY.match(line)
            block = top.group(1) if top and top.group(1) in CONFIG_BLOCKS else None
            skip_deeper_than, mcp_indent = None, None
            if block == "mcp_servers":
                kept.append("mcp_servers:")
                continue
        if block is None:
            continue
        if skip_deeper_than is not None:
            if indent > skip_deeper_than or (indent == skip_deeper_than and stripped.startswith("- ")):
                continue
            skip_deeper_than = None
        if block == "mcp_servers":
            # Server names only: their commands, env and headers stay behind.
            mcp_indent = indent if mcp_indent is None else mcp_indent
            name = _KEY_LINE.match(line)
            if indent == mcp_indent and name and not name.group(1).strip():
                kept.append("%s%s: {}" % (" " * indent, json.dumps(name.group(3).strip())))
            continue
        found = _KEY_LINE.match(line)
        if found and _SECRET_KEY.search(found.group(3).strip()):
            value = found.group(4).split(" #", 1)[0].strip()
            scrubbed = line.rstrip() if _says_nothing(found.group(3).strip(), value) else None
        else:
            scrubbed = _scrub_flow(line.rstrip())
        if scrubbed is None:
            if found:
                kept.append("%s%s: %s" % (found.group(1), found.group(3).strip(), json.dumps(SET)))
            # What is nested under it goes too: deeper lines, and a list
            # at the key's own column. In a list item ("- token: x") the
            # key sits two columns in, beside the item's other keys.
            in_item = found.group(1).strip() if found else stripped.startswith("- ")
            skip_deeper_than = indent + (2 if in_item else 0)
            continue
        kept.append(scrub_text(scrubbed))
    return "\n".join(kept) + "\n"


def env_key_names(text):
    """Names of the .env keys with a value that isn't an off flag, as
    app/services/platforms.py env_key_names reads them. Never the values."""
    names = {}
    for line in text.splitlines():
        found = _ENV_LINE.match(line)
        if not found:
            continue
        value = found.group(2).strip()
        if value[:1] in ("\"", "'"):
            end = value.find(value[0], 1)
            value = value[1:end] if end > 0 else value[1:]
        else:
            value = value.split(" #", 1)[0].strip()
        names[found.group(1)] = bool(value) and value.lower() not in _OFF_VALUES
    return sorted(name for name, is_set in names.items() if is_set)


# --- the archive ------------------------------------------------------------

class Archive(object):
    """The tar on stdout, and the names put in it (the manifest lists them)."""

    def __init__(self, out):
        self.tar = tarfile.open(fileobj=out, mode="w|", format=tarfile.GNU_FORMAT)
        self.members = []

    def _info(self, name, size, mtime):
        info = tarfile.TarInfo(name)
        info.size, info.mtime, info.mode = size, int(mtime), 0o600
        return info

    def add_bytes(self, name, data, mtime=None):
        self.tar.addfile(self._info(name, len(data), time.time() if mtime is None else mtime), io.BytesIO(data))
        self.members.append(name)

    def add_file(self, name, path):
        with open(path, "rb") as source:
            stat = os.fstat(source.fileno())
            self.tar.addfile(self._info(name, stat.st_size, stat.st_mtime), source)
        self.members.append(name)

    def close(self):
        self.tar.close()


def _read_capped(path):
    with open(path, "rb") as source:
        data = source.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        raise ValueError("%s is larger than %d bytes" % (os.path.basename(str(path)), MAX_TEXT_BYTES))
    return data


def _part(parts, name, collect):
    """Run one part of the collection, recording how it went: a part that
    fails says why and the rest still goes."""
    try:
        parts[name] = collect() or "ok"
    except FileNotFoundError:
        parts[name] = "missing"
    except Exception as error:  # noqa: BLE001 - one part failing must not stop the others
        # Scrubbed whole, then cut: a secret cut short no longer looks like one.
        parts[name] = "error: %s" % (scrub_text(str(error))[:200] or type(error).__name__)


def _collect_db(home, fingerprint, have, archive):
    if not fingerprint:
        raise FileNotFoundError("state.db")
    if have and have == fingerprint:
        return "unchanged"
    # SQLite fills the empty file mkstemp made, readable by this user only:
    # one it created itself would be as open as the umask (0644 in /tmp).
    handle, temp = tempfile.mkstemp(prefix="hermes-mirror-", suffix=".db")
    os.close(handle)
    try:
        snapshot_db(home / "state.db", temp)
        archive.add_file("state.db", temp)
    finally:
        for leftover in (temp, temp + "-journal"):
            try:
                os.unlink(leftover)
            except OSError:
                pass
    return "ok"


def _collect_config(home, archive):
    path = home / "config.yaml"
    text = _read_capped(path).decode("utf-8", errors="replace")
    archive.add_bytes("config.yaml", scrub_config(text).encode("utf-8"), os.stat(str(path)).st_mtime)


def _collect_memories(home, archive):
    found = False
    for name in MEMORY_FILES:
        path = home / "memories" / name
        if path.is_file():
            archive.add_bytes("memories/" + name, _read_capped(path), os.stat(str(path)).st_mtime)
            found = True
    if not found:
        raise FileNotFoundError("memories")


def _sendable(relative, max_parts):
    """Whether the dashboard will take a member named *relative*: it refuses
    a whole archive for one name it doesn't expect (agent_sync.MEMBER_RULES),
    so a skill nested absurdly deep, or a name with a backslash or longer
    than a file name gets, is left out here."""
    parts = relative.split("/")
    return len(parts) <= max_parts and all(
        0 < len(part) <= MAX_NAME_CHARS and "\\" not in part and "\x00" not in part for part in parts
    )


def _collect_skills(home, archive):
    root = home / "skills"
    if not root.is_dir():
        raise FileNotFoundError("skills")
    count = 0
    for folder, dirs, files in os.walk(str(root)):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_SKILL_DIRS)
        if "SKILL.md" not in files or count >= MAX_SKILLS:
            continue
        path = Path(folder) / "SKILL.md"
        relative = path.relative_to(home).as_posix()
        if not path.is_file() or path.is_symlink() or not _sendable(relative, MAX_SKILL_DEPTH + 2):
            continue
        try:
            archive.add_bytes(relative, _read_capped(path), os.stat(str(path)).st_mtime)
            count += 1
        except (OSError, ValueError):
            continue


def _collect_cron_outputs(home, archive):
    """The names and times of the cron runs' output files, as empty files:
    the Activity feed lists runs by them and never reads what they say."""
    root = home / "cron" / "output"
    if not root.is_dir():
        raise FileNotFoundError("cron/output")
    outputs = []
    for job in root.iterdir():
        if not job.is_dir() or job.is_symlink():
            continue
        for output in job.glob("*.md"):
            if not _sendable("cron/output/%s/%s" % (job.name, output.name), 4) or output.name == ".md":
                continue
            try:
                outputs.append((os.stat(str(output)).st_mtime, job.name, output.name))
            except OSError:
                continue
    for mtime, job, name in sorted(outputs, reverse=True)[:MAX_CRON_OUTPUTS]:
        archive.add_bytes("cron/output/%s/%s" % (job, name), b"", mtime)


def cli_fingerprint(home):
    """What changes when the cron jobs do (cron/jobs.json), so the two CLI
    calls are skipped while the dashboard's copy of their output is recent."""
    try:
        stat = os.stat(os.path.join(str(home), "cron", "jobs.json"))
        return "v%d:%d:%d" % (VERSION, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return "v%d:none" % VERSION


def _run_cli(hermes, home, *args):
    env = dict(os.environ)
    if home.resolve() != (Path.home() / ".hermes").resolve():
        env["HERMES_HOME"] = str(home)
    result = subprocess.run(
        [hermes] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, timeout=CLI_TIMEOUT_S, env=env,
    )
    if result.returncode != 0:
        said = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        tail = scrub_text(said)[-200:]  # in this order: a secret cut short no longer looks like one
        raise RuntimeError("hermes %s failed (exit %d): %s" % (" ".join(args), result.returncode, tail))
    return result.stdout


def _collect_cli(home, hermes, name, archive, *args):
    if not hermes:
        raise FileNotFoundError("hermes")
    # What a cron script printed as it failed is in the list: shown on the
    # dashboard's card, less any secret it printed.
    said = _run_cli(hermes, home, *args).decode("utf-8", errors="replace")
    archive.add_bytes(name, scrub_text(said).encode("utf-8")[:MAX_TEXT_BYTES])


def _collect_env_keys(home, archive):
    text = _read_capped(home / ".env").decode("utf-8-sig", errors="replace")
    archive.add_bytes("env_keys.json", json.dumps(env_key_names(text)).encode("utf-8"))


def collect(home, out, hermes="", have_db="", have_cli=""):
    """Write the archive for the Hermes home at *home* to *out*; the manifest
    goes last, so an archive that has one is whole."""
    home = Path(home)
    archive = Archive(out)
    parts = {}
    # As it was before the copy: a row written while the rest is collected
    # must show as a change to the next collection, not as already sent.
    fingerprint = db_fingerprint(home)
    _part(parts, "state.db", lambda: _collect_db(home, fingerprint, have_db, archive))
    _part(parts, "config.yaml", lambda: _collect_config(home, archive))
    _part(parts, "memories", lambda: _collect_memories(home, archive))
    _part(parts, "skills", lambda: _collect_skills(home, archive))
    _part(parts, "cron_output", lambda: _collect_cron_outputs(home, archive))
    cli = cli_fingerprint(home)
    if have_cli and have_cli == cli:
        parts["cron_list"] = parts["version"] = "unchanged"
    else:
        _part(parts, "cron_list", lambda: _collect_cli(home, hermes, "cron_list.txt", archive, "cron", "list", "--all"))
        _part(parts, "version", lambda: _collect_cli(home, hermes, "version.txt", archive, "--version"))
    _part(parts, "env_keys", lambda: _collect_env_keys(home, archive))
    manifest = {
        "collector": VERSION,
        "collected_at": time.time(),
        "parts": parts,
        "db_fingerprint": fingerprint,
        "cli_fingerprint": cli,
        "members": list(archive.members),
    }
    archive.add_bytes("manifest.json", json.dumps(manifest).encode("utf-8"))
    archive.close()
    return manifest


def main(argv=None, out=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", default="~/.hermes")
    parser.add_argument("--hermes", default="")
    parser.add_argument("--have-db", default="")
    parser.add_argument("--have-cli", default="")
    args = parser.parse_args(argv)
    home = Path(os.path.expanduser(args.home))
    if not home.is_dir():
        sys.stderr.write("No Hermes home at %s\n" % home)
        return 2
    hermes = os.path.expanduser(args.hermes) if args.hermes else ""
    collect(home, out or sys.stdout.buffer, hermes, args.have_db, args.have_cli)
    return 0


if __name__ == "__main__":
    sys.exit(main())
