"""Starts a Board card's work on the machine it was sent to.

This file runs on the OTHER machine (a mirror's Mac, or the device that
pressed Send), not in the dashboard: send_transport sends its source on
ssh's stdin to that machine's system Python (`python3 -I - --payload <b64>`).
So it uses the standard library only, keeps to Python 3.9 syntax (no
`X | Y` annotations that are evaluated, no match statements) and imports
nothing from `app`.

The payload is base64 JSON: {"v": 1, "mode": "probe" | "start" | "query",
"kind": "hermes" | "tool", "agent": "hermes" | "claude" | "codex", "command",
"args", "prompt_via", "background", "name_arg", "probe_args", "hermes_home",
"send_id", "name", "cwd", "prompt", "retry"}. It answers exactly one JSON
line on stdout, {"ok": true, "ref", "log", "again", "version", "warning"} or
{"ok": false, "error": "<a sentence>", "code": "not-found" | "not-signed-in" |
"bad-payload" | "start-failed" | "pending" | "unknown" | "not-started"}, and
exits 0 on success, 1 to 254 on its own errors, never 255 (that is ssh's).
"pending" and "unknown" are not failures: the send may have started (see
_claim, and _launch for a start that fails once the agent was started).
"not-started" is a query's answer, and a start's for a send a query closed.

A probe checks that the agent's CLI is there and signed in. A query (Check
again on the Board) reads the send's record and starts, makes, removes and
prunes nothing: it answers what that send started, "not-started" when the
record shows it never started anything, "pending" while its launcher is
still at work, or "unknown". Before it answers "not-started" it closes the
send, in its record, under the lock a start claims it under (_closing): no
start of that id starts anything after it, not one on its way already nor
the same form sent again, and each answers "not-started" (_claimed). One
that can't close the send answers "unknown". A start writes
the prompt to a file of the user's own (0600, in a 0700 folder) and starts
the agent from an argument list, never through a shell, with the prompt
after "--", in a file, or on its stdin: nothing the card says is ever read
as an option. The agent runs on after this script exits, and nothing it
starts holds ssh's pipes open: its output goes to a log file. A send's id
is claimed before anything starts, so the same send asked again starts
nothing and answers what the first one did, or, when the first one hasn't
answered, that it is still starting or that no one can tell. A start with
"retry": true (the dashboard holds the send as one that may have started)
never makes a record that isn't there, which may be one removed as old
after its run started (_prune): it answers "unknown". The prompt and the
token are never printed.
"""
import base64
import errno
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Each send's prompt and log, kept by its send id so a repeat starts nothing.
SENDS_DIR = Path.home() / ".cache" / "hermes-os-dashboard" / "sends"
# Claude Code's long-lived token, when the machine keeps one for runs over ssh.
TOKEN_FILE = Path.home() / ".config" / "hermes-os-dashboard" / "claude-oauth-token"

SEND_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
SEND_FILE = re.compile(r"([A-Za-z0-9_-]{16,64})\.(md|log|json)")
# Added to a record's name for its replacement while it is written (_replace):
# never a send's file. One a launcher left as it stopped goes with its send.
PARTIAL = ".partial"
# Sends older than this, and the oldest beyond this many, are removed.
KEEP_DAYS = 14
KEEP_SENDS = 200
# How long each command may take, in seconds.
VERSION_S = 10
HELP_S = 10
SIGN_IN_S = 15
TOOL_START_S = 60
AGENTS_S = 10
# A run started in the background that stops within this long didn't start,
# and the send says why instead of "Sent". Long enough for an agent to load
# and find out it can't run: a real Hermes with no provider key in an ssh
# login's bare environment took 3.0 s to exit on a laptop. A run that fails
# is reported as soon as it stops; one that works costs the whole wait.
SETTLE_S = 6
# Claude Code's session is looked at once, this long after it started, to
# tell the user when it is already waiting for them (a login, a prompt).
CLAUDE_CHECK_AFTER_S = 4
LINE_CHARS = 400
# A line of output with this many characters of the prompt in it isn't shown.
QUOTE_CHARS = 40
VERSION_CHARS = 80
REF_CHARS = 120
RECORD_BYTES = 64 * 1024
TOKEN_BYTES = 4096
# How long a send asked again waits for the same send's first launcher,
# still running, to answer, before it says "pending": under the transport's
# 90 s deadline with ssh's 5 s connect, so the repeat itself always answers.
REPEAT_WAIT_S = 60
# How often that wait looks.
REPEAT_POLL_S = 0.1
PENDING = ("This card is still starting on this machine: press Send again on this same form in a minute to see "
           "whether it started.")
UNKNOWN = ("This card may have started on this machine, but the launcher starting it stopped before it said: "
           "look at {} there before you send it again from a new Send form.")
NO_RECORD = ("This machine has no record of this send (it never got it, or the record was removed as old), so it "
             "can't tell whether it started: look at the agent's own sessions there before you send the card again "
             "from a new Send form.")
# A start that failed once the agent was started (_launch): the agent may run.
FAILED_UNKNOWN = ("This card may have started on this machine, but the launcher starting it failed ({}) before it "
                  "could tell: look at {} there before you send it again from a new Send form.")
# A tool that was to put itself in the background and exit, and ran out of time (_launch).
TIMED_OUT = ("This card may have started on this machine, but {} didn't finish starting within {}s: look at {} there "
             "before you send it again from a new Send form.")
# A start whose record couldn't be written (_keep): asked again, this machine can't tell.
UNKEPT = ("It started, but this machine couldn't save its record of the send ({}): asked again, it can only say "
          "the card may have started.")
# A query's answers: one that waits for nothing, and one that says nothing started.
QUERY_PENDING = "This card is still starting on this machine: check again in a minute to see whether it started."
STOPPED_CHECKING = "The launcher sending this card stopped before it started anything, so nothing of it runs here."
# A start of a send a query closed (_closing): nothing of it starts, ever.
CLOSED = ("Check again found that this send never started on this machine and closed it: it can't start now, so "
          "send the card from a new Send form.")
# A query that found the send never started, and couldn't close it: a start on its way could still carry it on.
UNCLOSED = ("Nothing of this send has started on this machine, but it couldn't be closed ({}), so a start of it still "
            "on its way could run: check again in a minute.")

MODES = ("probe", "start", "query")
AGENT_NAMES = {"hermes": "Hermes", "claude": "Claude Code", "codex": "Codex"}
KINDS = {"hermes": ("hermes",), "tool": ("claude", "codex")}
PROMPT_VIA = ("argv", "stdin", "file")
BACKGROUNDS = ("tool", "launcher")
TEXT_KEYS = ("command", "prompt_via", "background", "name_arg", "hermes_home", "send_id", "name", "cwd", "prompt")
LIST_KEYS = ("args", "probe_args")
# The exit code of each error: never 255, which is ssh's own.
EXIT_CODES = {"bad-payload": 2, "not-found": 3, "not-signed-in": 4, "start-failed": 5, "pending": 6, "unknown": 7,
              "not-started": 8}

# Claude Code's first line after `--bg`: "backgrounded · f509bf0c · <name>".
_BACKGROUNDED = re.compile(r"backgrounded\s+\S\s+([A-Za-z0-9_-]{1,64})\s+\S")
_HEX_ID = re.compile(r"\b[0-9a-f]{8}\b")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_NAME_DROPS = re.compile(r"[^A-Za-z0-9._-]+")


class Refused(Exception):
    """Nothing was started: the answer's code and the sentence the user sees."""

    def __init__(self, code, sentence):
        super().__init__(sentence)
        self.code = code
        self.sentence = sentence


def failure(code, sentence):
    return {"ok": False, "code": code, "error": sentence}


def success(ref="", log="", again=False, version="", warning=""):
    return {"ok": True, "ref": ref, "log": log, "again": again, "version": version, "warning": warning}


# ---------- the payload ----------

def read_payload(argv):
    """The payload from `--payload <base64 JSON>`, its values checked."""
    if len(argv) != 2 or argv[0] != "--payload":
        raise Refused("bad-payload", "The launcher was started without a send.")
    try:
        payload = json.loads(base64.b64decode(argv[1].encode("ascii"), validate=True).decode("utf-8"))
    except ValueError:
        raise Refused("bad-payload", "The launcher couldn't read what it was sent.")
    return _checked(payload)


def _bad(what):
    return Refused("bad-payload", "The launcher was sent a send it can't use ({}).".format(what))


def _checked(payload):
    if not isinstance(payload, dict) or isinstance(payload.get("v"), bool) or payload.get("v") != 1:
        raise _bad("v")
    if payload.get("mode") not in MODES:
        raise _bad("mode")
    if payload.get("agent") not in KINDS.get(payload.get("kind"), ()):
        raise _bad("kind")
    checked = {"mode": payload["mode"], "kind": payload["kind"], "agent": payload["agent"]}
    for key in TEXT_KEYS:
        value = payload.get(key, "")
        # A NUL can't be passed to a program: refused rather than cut short.
        if not isinstance(value, str) or "\x00" in value:
            raise _bad(key)
        checked[key] = value
    for key in LIST_KEYS:
        value = payload.get(key, [])
        if not isinstance(value, list) or not all(isinstance(word, str) and "\x00" not in word for word in value):
            raise _bad(key)
        checked[key] = list(value)
    if checked["prompt_via"] not in PROMPT_VIA:
        raise _bad("prompt_via")
    if checked["background"] not in BACKGROUNDS:
        raise _bad("background")
    if checked["name_arg"] and not checked["name_arg"].startswith("-"):
        raise _bad("name_arg")
    checked["retry"] = payload.get("retry", False)
    if not isinstance(checked["retry"], bool):
        raise _bad("retry")
    return checked


# ---------- what is on this machine ----------

def _expanded(path):
    """A path from agents.json on this machine: "~/" is this user's home."""
    if path == "~" or path.startswith("~/"):
        return str(Path.home()) + path[1:]
    return path


def _command(payload):
    command = _expanded(payload["command"])
    if not os.path.isabs(command) or not os.path.isfile(command) or not os.access(command, os.X_OK):
        raise Refused("not-found", "{} isn't on this machine.".format(payload["command"] or "The agent's command"))
    return command


def _folder(payload):
    """The folder the agent starts in, "" for none given."""
    if not payload["cwd"]:
        return ""
    folder = _expanded(payload["cwd"])
    if not os.path.isabs(folder) or not os.path.isdir(folder):
        raise Refused("not-found", "The folder {} isn't on this machine.".format(payload["cwd"]))
    return folder


def _token():
    """Claude Code's token from TOKEN_FILE, "" unless the file is this
    user's own and no one else can read it."""
    try:
        fd = os.open(str(TOKEN_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return ""
        token = handle.read(TOKEN_BYTES).decode("utf-8", "replace").strip()
    return token if token.isprintable() and " " not in token else ""


def _environment(payload, command):
    """The agent's environment: this one, with a PATH that finds the tools'
    own runtimes (an ssh login's is bare), Hermes's home, and Claude Code's
    token when the machine keeps one."""
    env = dict(os.environ)
    home = str(Path.home())
    path = [os.path.dirname(command), os.path.join(home, ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    if env.get("PATH"):
        path.append(env["PATH"])
    env["PATH"] = os.pathsep.join(path)
    if payload["agent"] == "hermes" and payload["hermes_home"]:
        hermes_home = _expanded(payload["hermes_home"])
        if not os.path.isabs(hermes_home):
            raise Refused("not-found", "The Hermes home {} isn't a full path: set remote_home in agents.json."
                          .format(payload["hermes_home"]))
        env["HERMES_HOME"] = hermes_home
    if payload["agent"] == "claude":
        token = _token()
        if token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    return env


# ---------- running a command ----------

def _stop(child):
    """Stop a command that ran out of time, and what it started with it."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        pass
    child.wait()


def _finish(argv, env, cwd, timeout, stdin, output):
    """Run *argv* to its exit, its output to *output* (a file, never a pipe
    a background service could keep open): its exit code, None when it ran
    out of time."""
    try:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=output, stderr=subprocess.STDOUT,
                                 start_new_session=True, close_fds=True)
    except OSError as error:
        raise Refused("start-failed", "{} couldn't be run: {}.".format(argv[0], error.strerror or error))
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _stop(child)
        return None


def _output(argv, env, cwd, timeout):
    """(exit code or None, what it printed) of a command that answers and exits."""
    with tempfile.TemporaryFile() as output:
        code = _finish(argv, env, cwd, timeout, subprocess.DEVNULL, output)
        output.seek(0)
        said = output.read(RECORD_BYTES)
    return code, _ANSI.sub("", said.decode("utf-8", "replace"))


def _lines(text):
    return [line.strip() for line in _ANSI.sub("", text).splitlines() if line.strip()]


def _quotes(line, prompt):
    """Whether *line* repeats the prompt: the whole line, or 40 characters of it."""
    if len(line) >= 12 and line in prompt:
        return True
    return any(line[at:at + QUOTE_CHARS] in prompt for at in range(len(line) - QUOTE_CHARS + 1))


def _safe(line, payload, limit=LINE_CHARS):
    """A line of an agent's output fit to show: one line, short, and never a
    piece of the prompt or the token ("" when it would be)."""
    line = "".join(char for char in line if char.isprintable()).strip()[:limit]
    token = _token() if payload["agent"] == "claude" else ""
    if token and token in line:
        line = line.replace(token, "[token]")
    return "" if _quotes(line, payload["prompt"]) else line


def _signed_out(said):
    """Whether a sign-in check printed JSON that says "loggedIn": false."""
    text = said.strip()
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1]):
        try:
            answer = json.loads(candidate)
        except ValueError:
            continue
        return isinstance(answer, dict) and answer.get("loggedIn") is False
    return False


def _not_signed_in(agent):
    if agent == "claude" and sys.platform == "darwin":
        return ("Claude Code isn't signed in for runs over ssh on this Mac: its sign-in may be in the macOS Keychain, "
                "which an ssh login can't read. Run `claude setup-token` on this Mac and save the token in "
                "~/.config/hermes-os-dashboard/claude-oauth-token (chmod 600).")
    return "{} isn't signed in on this machine: sign in there, then send again.".format(AGENT_NAMES[agent])


def _require_sign_in(payload, command, env):
    """Refused when the tool's own sign-in check fails or says it is signed
    out. Hermes has no such check, and a tool set up with no probe_args
    isn't asked."""
    if payload["agent"] == "hermes" or not payload["probe_args"]:
        return
    code, said = _output([command] + payload["probe_args"], env, str(Path.home()), SIGN_IN_S)
    if code != 0 or _signed_out(said):
        raise Refused("not-signed-in", _not_signed_in(payload["agent"]))


# ---------- probe ----------

def probe(payload):
    """Whether the agent is there and signed in, and its version."""
    command = _command(payload)
    _folder(payload)
    env = _environment(payload, command)
    home = str(Path.home())
    code, said = _output([command, "--version"], env, home, VERSION_S)
    lines = _lines(said)
    version = lines[0][:VERSION_CHARS] if code == 0 and lines else ""
    if payload["agent"] == "hermes":
        code, said = _output([command, "chat", "--help"], env, home, HELP_S)
        if code is None:
            raise Refused("start-failed", "Hermes on this machine didn't answer within {}s.".format(HELP_S))
        if "--query-file" not in said:
            raise Refused("start-failed", "Hermes on this machine is too old to be sent a card: update it.")
    else:
        _require_sign_in(payload, command, env)
    return success(version=version)


# ---------- the sends folder ----------

def _shown(path):
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


def _open_sends(make=True):
    """The sends folder, opened: made 0700 when it is missing, refused when
    it is a link or not this user's own. Without *make* (a query) nothing is
    made or changed: None when there is no sends folder."""
    unsafe = Refused("start-failed", "The sends folder {} can't be used: it must be a folder of your own, not a link."
                     .format(_shown(SENDS_DIR)))
    made = (SENDS_DIR.parent.parent, SENDS_DIR.parent, SENDS_DIR) if make else ()
    try:
        for folder in made:
            try:
                os.mkdir(str(folder), 0o700)
            except FileExistsError:
                pass
        sends = os.open(str(SENDS_DIR), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if make:
            raise unsafe
        return None
    except OSError:
        raise unsafe
    info = os.fstat(sends)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        os.close(sends)
        raise unsafe
    if make and stat.S_IMODE(info.st_mode) != 0o700:
        os.fchmod(sends, 0o700)
    return sends


def _prune(sends, keep):
    """Remove the sends older than KEEP_DAYS, then the oldest beyond
    KEEP_SENDS (counting the one being made), each send's files together.
    Only files named as a send's are touched; *keep* never is."""
    found = {}
    for name in os.listdir(sends):
        match = SEND_FILE.fullmatch(name)
        if not match or match.group(1) == keep:
            continue
        try:
            info = os.stat(name, dir_fd=sends, follow_symlinks=False)
        except OSError:
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            continue
        newest, names = found.get(match.group(1), (0.0, []))
        found[match.group(1)] = (max(newest, info.st_mtime), names + [name])
    oldest_kept = time.time() - KEEP_DAYS * 86400
    ordered = sorted(found.values(), key=lambda entry: entry[0], reverse=True)
    for index, (newest, names) in enumerate(ordered):
        if index < KEEP_SENDS - 1 and newest >= oldest_kept:
            continue
        for name in names + [name + PARTIAL for name in names if name.endswith(".json")]:
            try:
                os.unlink(name, dir_fd=sends)
            except OSError:
                pass


def _open_private(sends, name, flags):
    """A file of the sends folder for this user only, never through a link."""
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW, 0o600, dir_fd=sends)
    except OSError as error:
        # A link where a send's file goes: ELOOP, or EMLINK on the BSDs.
        if error.errno not in (errno.ELOOP, errno.EMLINK):
            raise
        raise Refused("start-failed", "The sends folder {} has a link named {}: remove it, then send again."
                      .format(_shown(SENDS_DIR), name))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused("start-failed", "The sends folder {} has something other than a file named {}."
                      .format(_shown(SENDS_DIR), name))
    if flags & (os.O_WRONLY | os.O_RDWR):
        os.fchmod(fd, 0o600)
    return fd


def _held(record):
    """Whether another launcher holds the lock on *record*: the send's first
    one, still at work. When none does, this one holds it now."""
    try:
        fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


def _contents(record):
    """What *record* says, as a dict; None when it says nothing readable."""
    os.lseek(record, 0, os.SEEK_SET)
    data = os.read(record, RECORD_BYTES)
    try:
        value = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _write(record, data):
    """Make *record* say *data*, one JSON object. A write that fails part
    way leaves what the record said before (the truncate failed), nothing,
    or the start of *data*, which is never a whole object: _contents reads
    the last two as nothing, which a later start or query answers "unknown"."""
    os.ftruncate(record, 0)
    os.lseek(record, 0, os.SEEK_SET)
    while data:
        data = data[os.write(record, data):]


def _replace(sends, name, data):
    """Make the record *name* say *data* whole, or leave it as it was: *data*
    goes to a file beside it whose name is never a send's (SEND_FILE), synced,
    then renamed over it, and the folder synced. Any step that fails removes
    that file and raises; one that fails after the rename leaves *data*."""
    temporary = name + PARTIAL
    try:
        fd = _open_private(sends, temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        try:
            _write(fd, data)
            os.fsync(fd)
        finally:
            _close(fd)
        os.rename(temporary, name, src_dir_fd=sends, dst_dir_fd=sends)
        os.fsync(sends)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=sends)
        except OSError:
            pass
        raise


def _close(fd):
    """Close *fd*. A close that fails says nothing of what this launcher
    started, so it never changes the answer."""
    try:
        os.close(fd)
    except OSError:
        pass


def _phase(record, phase):
    """Write how far the send has got into its record, which this launcher
    holds locked until _keep: "checking" while nothing has started (a
    launcher that stops then leaves a send the next one may carry on with),
    "spawning" from just before the agent starts (one that stops then, or
    fails, leaves a send no one can tell about)."""
    _write(record, json.dumps({"phase": phase}).encode("utf-8"))


def _own(record):
    """This launcher's hold on the send's *record*, which it is to start:
    the lock (never given to what it starts: every program gets close_fds,
    and Python's descriptors aren't inherited), and the record's phase."""
    fcntl.flock(record, fcntl.LOCK_EX)
    _phase(record, "checking")
    return record


def _repeat(record, log):
    """The answer to a send asked again whose first launcher started it."""
    fields = {key: record.get(key) if isinstance(record.get(key), str) else ""
              for key in ("ref", "log", "version", "warning")}
    return success(again=True, **fields)


def _refused_before(record):
    """The answer a first launcher gave when it started nothing."""
    code = record.get("code") if record.get("code") in EXIT_CODES else "start-failed"
    error = record.get("error") if isinstance(record.get("error"), str) else "The send couldn't be started."
    return failure(code, error)


def _closed(kept):
    """Whether a record says a query closed its send (_closing)."""
    return kept is not None and kept.get("phase") == "closed"


def _claimed(sends, name, log, waited, retry):
    """One look at the send's record, under the sends folder's lock: its
    descriptor, locked, when this launcher is to start the send; an answer;
    or None while the send's first launcher still holds it. A *retry* makes
    no record that isn't there: that send may have started, and its record
    been removed as old since (_prune). A send a query closed is never
    started, made or removed again, by any start of it."""
    make = not retry
    for _ in range(3):
        if make:
            try:
                return _own(_open_private(sends, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                pass
        try:
            record = _open_private(sends, name, os.O_RDWR)
        except FileNotFoundError:
            if not make:
                return failure("unknown", NO_RECORD)
            continue
        except OSError:
            return failure("unknown", UNKNOWN.format(_shown(log)))
        if _held(record):
            os.close(record)
            return None
        kept = _contents(record)
        if _closed(kept):
            # A query found it never started and said so: nothing of it starts now.
            os.close(record)
            return failure("not-started", CLOSED)
        if kept is not None and kept.get("phase") == "checking" and "ok" not in kept:
            # Its launcher stopped before it started anything: this one carries on.
            return _own(record)
        os.close(record)
        if kept is None or kept.get("ok") not in (True, False):
            # Its launcher stopped while it started the agent, or the record is
            # an empty one from a launcher before this one: no one can tell.
            return failure("unknown", UNKNOWN.format(_shown(log)))
        if kept["ok"] is True:
            return _repeat(kept, log)
        if waited:
            return _refused_before(kept)
        # A first one that failed started nothing, so this one may try again.
        try:
            os.unlink(name, dir_fd=sends)
        except FileNotFoundError:
            pass
        make = True
    raise Refused("start-failed", "This send's record couldn't be made in {}.".format(_shown(SENDS_DIR)))


def _await(sends, name, until):
    """Wait, until *until* at most, for the launcher that holds the send's
    record to let it go: it answered, or it stopped."""
    try:
        record = _open_private(sends, name, os.O_RDONLY | os.O_NONBLOCK)
    except (OSError, Refused):
        return
    try:
        while time.monotonic() < until:
            if not _held(record):
                return
            time.sleep(REPEAT_POLL_S)
    finally:
        os.close(record)


def _claim(sends, send_id, log, retry):
    """This send's record, made now (its descriptor, locked) before anything
    starts, or the answer for the send with this id that came first: what it
    started; what it answered, when this one waited for it; "pending" while
    it is still at work after REPEAT_WAIT_S; "unknown" when it stopped while
    starting the agent, or, for a *retry*, when its record isn't there.
    Never that a run started unless one did."""
    name = send_id + ".json"
    until = time.monotonic() + REPEAT_WAIT_S
    waited = False
    while True:
        fcntl.flock(sends, fcntl.LOCK_EX)
        try:
            claimed = _claimed(sends, name, log, waited, retry)
        finally:
            fcntl.flock(sends, fcntl.LOCK_UN)
        if claimed is not None:
            return claimed
        if time.monotonic() >= until:
            return failure("pending", PENDING)
        _await(sends, name, until)
        waited = True


def _keep(record, answer):
    """Write the answer into the send's record, close it (which lets its
    lock go), and return the answer. "unknown" isn't written: the record
    still says "spawning", which answers the same to whoever asks next. A
    start whose record can't be written is still a start, with a warning:
    what the write left reads as "unknown" (_write), never as a send that
    didn't start. Only a failure's write that fails raises."""
    try:
        if answer.get("code") == "unknown":
            return answer
        kept = {key: answer.get(key) for key in ("ok", "ref", "log", "version", "warning", "code", "error")
                if key in answer}
        try:
            _write(record, json.dumps(kept).encode("utf-8"))
        except Exception as error:
            if not answer["ok"]:
                raise
            reason = error.strerror if isinstance(error, OSError) and error.strerror else type(error).__name__
            warning = " ".join(part for part in (answer["warning"], UNKEPT.format(reason)) if part)
            return dict(answer, warning=warning)
        return answer
    finally:
        _close(record)


# ---------- query ----------

def _closing(sends, name, sentence):
    """"not-started" (with *sentence*), once the send's record says a query
    closed it, {"phase": "closed", "error": sentence}, written and synced to
    disk: from then on no start of its id starts anything (_claimed),
    whether it is on its way already or comes later. The caller holds the
    sends folder's lock and the record's own, which no launcher held: no
    start can claim the send in between. "unknown" when the record can't be
    written: a start on its way could still carry the send on. A write that
    fails part way leaves the record as it was (_replace), so the next check
    can still close it."""
    try:
        # A record this user can't write to is left alone, as before.
        _close(_open_private(sends, name, os.O_RDWR | os.O_NONBLOCK))
        _replace(sends, name, json.dumps({"phase": "closed", "error": sentence}).encode("utf-8"))
    except (OSError, Refused) as error:
        reason = error.strerror if isinstance(error, OSError) and error.strerror else type(error).__name__
        return failure("unknown", UNCLOSED.format(reason))
    return failure("not-started", sentence)


def _recorded(sends, name, log):
    """What the send's record says, read under the sends folder's lock (the
    caller's) and the record's own, as _claimed would find it: what it
    started; "not-started" when it shows nothing did (its first launcher
    failed, or stopped before it started anything), once the send is closed
    (_closing); "pending" while a launcher holds it; "unknown" when no one
    can tell. Only a send that never started is written to."""
    try:
        record = _open_private(sends, name, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return failure("unknown", NO_RECORD)
    except (OSError, Refused):
        return failure("unknown", UNKNOWN.format(_shown(log)))
    try:
        if _held(record):
            return failure("pending", QUERY_PENDING)
        kept = _contents(record)
        if _closed(kept):
            error = kept.get("error")
            return failure("not-started", error if isinstance(error, str) else CLOSED)
        if kept is not None and kept.get("phase") == "checking" and "ok" not in kept:
            return _closing(sends, name, STOPPED_CHECKING)
        if kept is None or kept.get("ok") not in (True, False):
            return failure("unknown", UNKNOWN.format(_shown(log)))
        if kept["ok"] is True:
            return _repeat(kept, log)
        # Its own code isn't passed on: the dashboard must never take the query's
        # own failure ("start-failed", say) for one that proves nothing started.
        return _closing(sends, name, _refused_before(kept)["error"])
    finally:
        os.close(record)


def query(payload):
    """What the send with this id did, from its record alone (Check again):
    nothing is started, made, removed or pruned, the sends folder included,
    so a record that is missing stays missing ("unknown"). The one write is
    to the record of a send that never started, which closes it (_closing)."""
    send_id = payload["send_id"]
    if not SEND_ID.fullmatch(send_id):
        raise _bad("send_id")
    log_path = str(SENDS_DIR / (send_id + ".log"))
    sends = _open_sends(make=False)
    if sends is None:
        return failure("unknown", NO_RECORD)
    try:
        fcntl.flock(sends, fcntl.LOCK_EX)
        try:
            return _recorded(sends, send_id + ".json", log_path)
        finally:
            fcntl.flock(sends, fcntl.LOCK_UN)
    finally:
        os.close(sends)


# ---------- start ----------

def _name(payload):
    """The run's name as the tool is given it: letters, digits, ".", "_", "-"."""
    return _NAME_DROPS.sub("-", payload["name"]).strip(".-")[:64]


def _argv(payload, command, folder, prompt_path):
    """The agent's argument list. Never a shell: the prompt is one argument
    after "--", a file, or the agent's stdin."""
    args = payload["args"]
    if payload["agent"] == "hermes":
        argv = [command, "chat", "--query-file", prompt_path, "--oneshot", "-Q"] + args
        return argv + (["--in", folder] if folder else [])
    if payload["prompt_via"] == "stdin":
        return [command] + args
    name = _name(payload)
    named = [payload["name_arg"] + "=" + name] if payload["name_arg"] and name else []
    last = payload["prompt"] if payload["prompt_via"] == "argv" else prompt_path
    return [command] + args + named + ["--", last]


def _log_text(sends, name):
    try:
        fd = _open_private(sends, name, os.O_RDONLY | os.O_NONBLOCK)
    except (OSError, Refused):
        return ""
    with os.fdopen(fd, "rb") as handle:
        handle.seek(max(0, os.fstat(handle.fileno()).st_size - RECORD_BYTES))
        return handle.read(RECORD_BYTES).decode("utf-8", "replace")


def _stopped(payload, said, code):
    """The sentence for a run that failed to start: that it did, and its
    last line of output, said to be the agent's (the Send form shows it, and
    "run `hermes model`" must not read as the dashboard's own advice)."""
    agent = AGENT_NAMES[payload["agent"]]
    what = "{} stopped as it started.".format(agent)
    lines = _lines(said)
    line = _safe(lines[-1], payload, LINE_CHARS - len(what) - len(" It said: ")) if lines else ""
    if line:
        return "{} It said: {}".format(what, line)
    return "{} stopped as it started (exit {}).".format(agent, code)


def _ref(payload, said):
    """(the run's id, whether it is a session id) from what the tool printed."""
    lines = _lines(said)
    for line in lines:
        match = _BACKGROUNDED.search(line)
        if match:
            return match.group(1), True
    match = _HEX_ID.search("\n".join(lines))
    if match:
        return match.group(0), True
    return (_safe(lines[-1], payload, REF_CHARS) if lines else ""), False


def _waiting(command, ref, env, cwd):
    """A warning when Claude Code's new session already waits for the user
    (a login that expired, a question). Any trouble reading it: none."""
    time.sleep(CLAUDE_CHECK_AFTER_S)
    try:
        code, said = _output([command, "agents", "--json", "--all"], env, cwd, AGENTS_S)
        sessions = json.loads(said) if code == 0 else []
    except (Refused, OSError, ValueError):
        return ""
    if not isinstance(sessions, list):
        return ""
    blocked = any(isinstance(session, dict) and session.get("id") == ref and session.get("state") == "blocked"
                  for session in sessions)
    return "It started but is waiting for you: claude attach {}".format(ref) if blocked else ""


def _launch(payload, command, folder, env, sends, log_path, record):
    """Start the agent. Until the record says "spawning", an error raises:
    nothing has started. From then on only what this launcher saw itself
    (Refused: the agent couldn't be run, or stopped as it started) says it
    didn't start; any other error may come after the agent started, and so may
    a tool's hang (it had started its session in the background, and never
    exited), so it answers "unknown", and the record is left at "spawning"."""
    send_id = payload["send_id"]
    prompt_name, log_name = send_id + ".md", send_id + ".log"
    prompt_fd = _open_private(sends, prompt_name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    with os.fdopen(prompt_fd, "wb") as prompt_file:
        prompt_file.write(payload["prompt"].encode("utf-8"))
    argv = _argv(payload, command, folder, str(SENDS_DIR / prompt_name))
    cwd = folder or str(Path.home())
    log = _open_private(sends, log_name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    stdin = subprocess.DEVNULL
    try:
        if payload["prompt_via"] == "stdin":
            # The file itself, not a pipe: the agent reads it after this script exits.
            stdin = _open_private(sends, prompt_name, os.O_RDONLY)
        _phase(record, "spawning")
        try:
            if payload["background"] == "tool":
                # The tool puts itself in the background and exits.
                code = _finish(argv, env, cwd, TOOL_START_S, stdin, log)
                if code is None:
                    return failure("unknown", TIMED_OUT.format(AGENT_NAMES[payload["agent"]], TOOL_START_S,
                                                               _shown(log_path)))
                said = _log_text(sends, log_name)
                if code != 0:
                    raise Refused("start-failed", _stopped(payload, said, code))
                ref, is_session = _ref(payload, said)
                warning = _waiting(command, ref, env, cwd) if payload["agent"] == "claude" and is_session else ""
                return success(ref=ref, log=log_path, warning=warning)
            # The agent runs on, in a session of its own, after this script exits.
            try:
                child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=log, stderr=subprocess.STDOUT,
                                         start_new_session=True, close_fds=True)
            except OSError as error:
                raise Refused("start-failed", "{} couldn't be started: {}.".format(
                    AGENT_NAMES[payload["agent"]], error.strerror or error))
            try:
                code = child.wait(timeout=SETTLE_S)
            except subprocess.TimeoutExpired:
                code = None
            if code:
                raise Refused("start-failed", _stopped(payload, _log_text(sends, log_name), code))
            return success(ref=str(child.pid), log=log_path)
        except Refused:
            raise
        except Exception as error:
            return failure("unknown", FAILED_UNKNOWN.format(type(error).__name__, _shown(log_path)))
    finally:
        _close(log)
        if stdin is not subprocess.DEVNULL:
            _close(stdin)


def start(payload):
    """Start the agent on the prompt, once per send id."""
    command = _command(payload)
    folder = _folder(payload)
    env = _environment(payload, command)
    send_id = payload["send_id"]
    if not SEND_ID.fullmatch(send_id):
        raise _bad("send_id")
    log_path = str(SENDS_DIR / (send_id + ".log"))
    sends = _open_sends()
    try:
        _prune(sends, send_id)
        record = _claim(sends, send_id, log_path, payload["retry"])
        if isinstance(record, dict):
            return record
        try:
            # A tool that isn't signed in would start and sit at its login:
            # asked first, so nothing starts and the send can be made again.
            _require_sign_in(payload, command, env)
            answer = _launch(payload, command, folder, env, sends, log_path, record)
        except Refused as refused:
            answer = failure(refused.code, refused.sentence)
        except Exception as error:
            answer = failure("start-failed", "The launcher stopped with an error ({}).".format(type(error).__name__))
        return _keep(record, answer)
    finally:
        _close(sends)


def main(argv):
    try:
        payload = read_payload(argv)
        answer = {"probe": probe, "start": start, "query": query}[payload["mode"]](payload)
    except Refused as refused:
        answer = failure(refused.code, refused.sentence)
    except Exception as error:
        answer = failure("start-failed", "The launcher stopped with an error ({}).".format(type(error).__name__))
    sys.stdout.write(json.dumps(answer) + "\n")
    sys.stdout.flush()
    return 0 if answer["ok"] else EXIT_CODES.get(answer["code"], 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
