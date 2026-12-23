"""Starting a Board card's work on another machine, over ssh.

A send to Hermes on a mirror (kind "hermes-ssh") or to Claude Code or Codex
on the device that pressed Send ("tool-ssh") runs app/services/send_launcher.py
there: its source on ssh's stdin, under the machine's own Python, with one
base64 JSON payload as its only argument (`python3 -I - --payload <b64>`).
The launcher starts the agent in the background and answers one JSON line.

The ssh line, per host (as agent_sync.ssh_command): BatchMode, a connect
timeout, keepalives, no forwarding, the host's own options, then "--", the
host and the remote command, one shlex-quoted word per argument. The card's
text, the user's message and every value from agents.json but the host, its
ssh options and the remote Python travel inside the base64 payload, so
neither ssh nor a shell on either machine reads them. The next host is tried only when ssh
itself failed (exit 255 or a signal, and nothing on stdout), never once a
launcher answered: a run that started is never started again elsewhere. For
a start, only when ssh failed before the remote command could run
(_BEFORE_REMOTE): one that runs out of time, that ssh lost after it
connected, or whose launcher was killed there, ends the attempts and raises
SendUnknown, since it may have started; the same send asked again finds out
from the launcher's record.

A probe (is the machine there, is the agent's CLI there and signed in) is
kept for a while, and only one runs at a time per machine and command:
another caller waits for its answer. A query (Check again: what did this
send do there?) reads the launcher's record of a send and starts nothing;
one that finds the send never started closes it there first, so that no
start of it starts anything after (NotStarted, to a start too).

Nothing here logs the prompt, the payload or a token: the host, the exit
code and the reason only.
"""
import base64
import json
import logging
import re
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.send_targets import Remote, SendTarget

logger = logging.getLogger(__name__)

LAUNCHER = Path(__file__).with_name("send_launcher.py")
CONNECT_TIMEOUT_S = 5
# How long a probe's answer is kept: a good one, and one that failed.
PROBE_OK_S = 60
PROBE_FAILED_S = 20
# How long a start may take, ssh's connect included, before it is given up.
START_DEADLINE_S = 90
# How long a probe may take on one host: the launcher's version and sign-in
# checks (10 s and 15 s at most), and the connect.
PROBE_DEADLINE_S = 45
# How long a query (Check again) may take on one host: a look at one file,
# and the connect.
QUERY_DEADLINE_S = 30
# The prompt's limit, and the encoded payload's: it is one argument of the
# command line on both machines, and Linux allows 131,072 bytes for one.
PROMPT_MAX_BYTES = 64_000
PAYLOAD_MAX_BYTES = 120_000
REASON_CHARS = 200
# The launcher's codes for a send that may have started (send_launcher._claim).
UNKNOWN_CODES = ("pending", "unknown")
# Its code for a send whose record shows it never started anything: a query's
# answer, and a start's once a query closed that send (send_launcher._closing).
NOT_STARTED_CODE = "not-started"
# The most of ssh's stdout and stderr that is read, from their end.
OUTPUT_BYTES = 1024 * 1024
SENTENCE_CHARS = 400
TOO_LONG = "This card is too long to send: shorten it or its comments."
# A run of base64 long enough to be a piece of a payload, not a word.
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{16,}")
# ssh's last line when it failed before the remote command could run, so
# the launcher never started there: only then is a start tried on the next
# host and the machine called unreachable. Any other failure with no answer
# (a keepalive's "Timeout, server … not responding.", a broken pipe,
# "Connection to … closed by remote host.", "Connection reset by …", nothing
# said, ssh killed) can come after the launcher started the agent.
_BEFORE_REMOTE = tuple(re.compile(pattern) for pattern in (
    # connect() failed (refused, timed out, no route, network unreachable): no connection.
    r"^ssh: connect to host \S+ port \d+: ",
    # The host's name didn't resolve: nothing was reached.
    r"^ssh: Could not resolve hostname ",
    # Authentication failed: there is no session to run a command in.
    r"^(\S+: )?Permission denied \(",
    # The host key didn't match: ssh stops before it authenticates.
    r"^Host key verification failed\.",
    # The version exchange, the first thing said on a connection, failed.
    r"^kex_exchange_identification: ",
    r"^Connection timed out during banner exchange",
    # No algorithm both sides know: the key exchange never finished.
    r"^Unable to negotiate with ",
    # The server closed while ssh waited for it in the key exchange or the
    # authentication. A session's connection that closes says "Connection
    # to <host> closed by remote host." instead.
    r"^Connection closed by \S+ port \d+$",
    # ssh itself couldn't be started here (_run).
    r"^could not start ",
))

_now = time.time
# What identifies a machine and its agent's command (_key) -> Reach, as the
# last probe left it.
_reach_cache: dict = {}
# The same key -> the probe in flight for it.
_probing: dict = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class Reach:
    """Whether a target answered: `text` says so in a few words."""
    ok: bool
    text: str
    checked_at: float
    version: str = ""


@dataclass(frozen=True)
class Started:
    """A run the launcher started: its id there (`ref`), the host that took
    it, its log on that machine, whether this send had started it before, and
    anything the user should know about a run that did start (`warning`: a
    session that is already waiting for them, say)."""
    ref: str
    host: str
    log: str
    again: bool = False
    warning: str = ""


class SendFailed(RuntimeError):
    """Nothing was started. `reason` is the sentence the user sees;
    `unreachable` says ssh couldn't reach the machine at all."""

    def __init__(self, reason: str, *, unreachable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.unreachable = unreachable


class SendUnknown(SendFailed):
    """The card may have started: the launcher there says the same send is
    still starting, or that it can't tell whether it started, or ssh
    stopped (or ran out of time) before the launcher answered. `reason` says
    so, and that pressing Send again on the same form finds out (the same
    send id reaches the same record there). Never `unreachable`."""


class NotStarted(SendFailed):
    """A query's answer (Check again): the launcher's record of the send
    shows it never started anything there, as it failed or as its launcher
    stopped before it started the agent, and the launcher closed it, so no
    start of it starts anything after. A start's answer once a query closed
    the send: nothing of it started, or ever will. `reason` is the
    launcher's sentence."""


@dataclass
class _Flight:
    """A probe in flight: `done` once its `answer` is in."""
    done: threading.Event = field(default_factory=threading.Event)
    answer: Reach | None = None
    waiting: int = 0


@dataclass(frozen=True)
class _Outcome:
    """How a run of the launcher on a target's hosts went: the launcher's
    answer (None when there was none), the host it came from, and, without
    one, why (`unreachable`: ssh reached no host; `timed_out`: a start took
    the whole deadline, so it may have started; `cut_off`: ssh stopped, or
    the launcher was killed there, with no answer after it may have run)."""
    answer: dict | None
    host: str
    reason: str = ""
    unreachable: bool = False
    timed_out: bool = False
    cut_off: bool = False


# ---------- the ssh line ----------

def _attempts(remote: Remote, payload_b64: str, connect_timeout: int) -> list[tuple[str, list[str]]]:
    """(host, argv) for each way to reach *remote*, in order. The remote
    command is one shlex-quoted word per argument, and "--" ends ssh's
    options: no host and no value can be read as one."""
    command = " ".join(shlex.quote(part) for part in (remote.remote_python, "-I", "-", "--payload", payload_b64))
    return [(host, [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
        # A laptop that sleeps mid-run: give up rather than hang.
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
        "-o", "ClearAllForwardings=yes",
        *options, "--", host, command,
    ]) for host, options in remote.hosts]


def _timed_out(timeout: float) -> bytes:
    return f"timed out after {timeout:g}s".encode()


def _run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, bytes]:
    """Run *argv* with *stdin*: (exit code, stdout, stderr). The one place a
    process starts: tests replace it (tests/conftest.py, and
    tests/fake_send_launcher.py to run the launcher here).
    Its output goes to files, not pipes, so nothing ssh leaves running (a
    shared connection kept open) can hold this up past its timeout."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            done = subprocess.run(argv, input=stdin, stdout=out, stderr=err, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 255, b"", _timed_out(timeout)
        except OSError as error:
            return 255, b"", f"could not start {argv[0]}: {error.strerror or error}".encode()
        return done.returncode, _tail(out), _tail(err)


def _tail(output) -> bytes:
    """The end of what was written to *output*: the launcher answers in
    its last line, ssh says why it failed in its last."""
    size = output.seek(0, 2)
    output.seek(max(0, size - OUTPUT_BYTES))
    return output.read()


# ---------- reading an answer ----------

def _answer(stdout: bytes) -> dict | None:
    """The launcher's answer: its last non-empty line of output, as JSON."""
    lines = [line for line in stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        answer = json.loads(lines[-1])
    except ValueError:
        return None
    return answer if isinstance(answer, dict) and isinstance(answer.get("ok"), bool) else None


def _one_line(text, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())[:limit]


def _said(stderr: bytes, code: int, encoded: str) -> str:
    """The last line ssh (or the shell there) wrote, as one short line, with
    any piece of the payload a shell might have echoed taken out."""
    lines = [line for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return f"ssh exited with {code}"
    line = _BASE64_RUN.sub(lambda run: "[payload]" if run.group(0) in encoded else run.group(0), lines[-1])
    return _one_line(line, REASON_CHARS)


def _before_remote(stdout: bytes, stderr: bytes) -> bool:
    """Whether ssh failed before the remote command could run: nothing on
    stdout, and ssh's last line one of _BEFORE_REMOTE."""
    if stdout.strip():
        return False
    lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    return bool(lines) and any(pattern.search(lines[-1]) for pattern in _BEFORE_REMOTE)


def _where(target: SendTarget) -> str:
    """The target's place, as a sentence starts with it ("The laptop")."""
    place = target.place or target.label
    return place[:1].upper() + place[1:]


def _sentence(answer: dict, target: SendTarget) -> str:
    """The launcher's own sentence for what went wrong."""
    return _one_line(answer.get("error"), SENTENCE_CHARS) or f"{_where(target)} couldn't start {target.label}."


def _encoded(payload: dict) -> str:
    return base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _reached(target: SendTarget, encoded: str, mode: str, timeout: float) -> _Outcome:
    """Run the launcher with the *encoded* payload on the target's hosts, in
    order, until one answers or fails in a way another host wouldn't change."""
    attempts = _attempts(target.remote, encoded, CONNECT_TIMEOUT_S)
    if not attempts:
        return _Outcome(None, "", "no address is set for it", unreachable=True)
    source = LAUNCHER.read_bytes()
    reason, host = "", ""
    for host, argv in attempts:
        code, stdout, stderr = _run(argv, source, timeout)
        answer = _answer(stdout)
        logger.info("Send to %s (%s) on %s: exit %s", target.id, mode, host, code)
        if answer is not None:
            return _Outcome(answer, host)
        reason = _said(stderr, code, encoded)
        if mode == "start" and stderr == _timed_out(timeout):
            logger.warning("Send to %s on %s: %s", target.id, host, reason)
            return _Outcome(None, host, reason, timed_out=True)
        # 255 is ssh's own; from 128 on, the shell there says a signal ended the launcher, whatever it had started.
        ssh_failed, killed_there = code == 255 or code < 0, 128 <= code < 255
        if mode == "start" and (killed_there or ssh_failed and not _before_remote(stdout, stderr)):
            # ssh stopped after it may have run the launcher: another host could start the card twice.
            logger.warning("Send to %s on %s: ssh stopped before the launcher answered: %s", target.id, host, reason)
            return _Outcome(None, host, reason, cut_off=True)
        if ssh_failed:
            # ssh itself failed: the launcher never ran there.
            logger.warning("Send to %s: %s isn't reachable: %s", target.id, host, reason)
            continue
        logger.warning("Send to %s on %s: the launcher didn't answer: %s", target.id, host, reason)
        return _Outcome(None, host, reason)
    return _Outcome(None, host, reason, unreachable=True)


def _clean(text: str) -> str:
    """Text a program can be given: no NUL, no lone surrogate."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _payload(target: SendTarget, mode: str, *, send_id: str = "", prompt: str = "", name: str = "",
             cwd: str = "", retry: bool = False) -> dict:
    """What the launcher is sent (send_launcher's docstring)."""
    remote = target.remote
    tool = target.kind == "tool-ssh"
    return {
        "v": 1, "mode": mode, "kind": "tool" if tool else "hermes",
        "agent": target.device.agent if tool and target.device else "hermes",
        "command": remote.command, "args": list(remote.args), "prompt_via": remote.prompt_via,
        "background": remote.background, "name_arg": remote.name_arg, "probe_args": list(remote.probe_args),
        "hermes_home": remote.hermes_home, "send_id": send_id, "name": _clean(name), "cwd": cwd,
        "prompt": _clean(prompt), "retry": retry,
    }


def _not_reached(target: SendTarget, outcome: _Outcome) -> str:
    return f"{_where(target)} was reached but the launcher didn't run there: {outcome.reason}"


# ---------- probe ----------

def _key(target: SendTarget) -> tuple:
    """What identifies the machine and the agent's command a probe checks."""
    remote = target.remote
    agent = target.device.agent if target.device else target.kind
    return (agent, remote.hosts, remote.remote_python, remote.command, remote.probe_args, remote.hermes_home,
            remote.cwd)


def _fresh(reach: Reach | None) -> Reach | None:
    if reach is None:
        return None
    kept_for = PROBE_OK_S if reach.ok else PROBE_FAILED_S
    return reach if _now() - reach.checked_at < kept_for else None


def _without_ssh(target: SendTarget) -> Reach | None:
    """The answer for a target no probe goes to: this machine, or one that
    can't be sent to."""
    if target.kind == "hermes-local":
        return Reach(ok=True, text="Runs here", checked_at=_now())
    if not target.available or target.remote is None:
        return Reach(ok=False, text=target.why_not or f"{target.label} can't be sent to.", checked_at=_now())
    return None


def _reach(target: SendTarget) -> Reach:
    """Probe the target now."""
    outcome = _reached(target, _encoded(_payload(target, "probe", cwd=target.remote.cwd)), "probe",
                       PROBE_DEADLINE_S)
    answer = outcome.answer
    if answer is None:
        text = f"Not reachable: {outcome.reason}" if outcome.unreachable else _not_reached(target, outcome)
        return Reach(ok=False, text=text, checked_at=_now())
    if not answer["ok"]:
        return Reach(ok=False, text=_sentence(answer, target), checked_at=_now())
    version = _one_line(answer.get("version"), 80)
    return Reach(ok=True, text=f"Reachable · {version}" if version else "Reachable", checked_at=_now(),
                 version=version)


def probe(target: SendTarget, *, fresh: bool = False) -> Reach:
    """Whether *target* can be reached and its agent is there and signed in.
    Blocking; kept in _reach_cache. hermes-local: Reach(True, "Runs here", now).
    With *fresh* a kept answer isn't used, but one in flight is."""
    known = _without_ssh(target)
    if known is not None:
        return known
    key = _key(target)
    with _lock:
        flight = _probing.get(key)
        if flight is None:
            kept = None if fresh else _fresh(_reach_cache.get(key))
            if kept is not None:
                return kept
            flight = _probing[key] = _Flight()
            mine = True
        else:
            flight.waiting += 1
            mine = False
    if not mine:
        # Another caller is probing this machine: its answer is this one's.
        flight.done.wait(timeout=PROBE_DEADLINE_S * len(target.remote.hosts) + CONNECT_TIMEOUT_S)
        with _lock:
            flight.waiting -= 1
        if flight.answer is not None:
            return flight.answer
        return Reach(ok=False, text="Not reachable: the check didn't finish", checked_at=_now())
    try:
        flight.answer = _reach(target)
        with _lock:
            _reach_cache[key] = flight.answer
        return flight.answer
    finally:
        with _lock:
            _probing.pop(key, None)
        flight.done.set()


def cached_reach(target: SendTarget) -> Reach | None:
    """The last probe's answer while it is fresh, None otherwise. Never blocks."""
    known = _without_ssh(target)
    if known is not None:
        return known
    with _lock:
        return _fresh(_reach_cache.get(_key(target)))


# ---------- start ----------

def _remember(target: SendTarget, ok: bool, text: str) -> None:
    """What a start found out about the machine, kept as a probe's answer
    would be (a good one keeps the version the last probe saw)."""
    key = _key(target)
    with _lock:
        before = _reach_cache.get(key)
        version = before.version if ok and before is not None and before.ok else ""
        if version:
            text = f"Reachable · {version}"
        _reach_cache[key] = Reach(ok=ok, text=text, checked_at=_now(), version=version)


def start(target: SendTarget, *, send_id: str, prompt: str, name: str, cwd: str, retry: bool = False) -> Started:
    """Start *prompt* on *target* in the background. Blocking; raises
    SendFailed, SendUnknown when the card may have started, or NotStarted
    when Check again closed that send there (nothing of it ever starts).
    *retry*: the same form's send, which may have started (the Board holds
    it as unknown): the launcher then never starts it from a record that
    isn't there, and answers "unknown"."""
    if target.kind == "hermes-local":
        raise SendFailed(f"{target.label} runs here: it isn't started over ssh.")
    known = _without_ssh(target)
    if known is not None:
        raise SendFailed(known.text)
    if len(prompt.encode("utf-8", "replace")) > PROMPT_MAX_BYTES:
        raise SendFailed(TOO_LONG)
    encoded = _encoded(_payload(target, "start", send_id=send_id, prompt=prompt, name=name, cwd=cwd, retry=retry))
    if len(encoded) > PAYLOAD_MAX_BYTES:
        raise SendFailed(TOO_LONG)
    outcome = _reached(target, encoded, "start", START_DEADLINE_S)
    answer = outcome.answer
    if answer is None and outcome.unreachable:
        _remember(target, False, f"Not reachable: {outcome.reason}")
        raise SendFailed(f"{_where(target)} isn't reachable: {outcome.reason}", unreachable=True)
    if answer is None and outcome.timed_out:
        raise SendUnknown(f"{_where(target)} didn't answer within {START_DEADLINE_S}s, so the card may have "
                          "started there: press Send again on this same form to check.")
    if answer is None and outcome.cut_off:
        raise SendUnknown(f"{_where(target)} stopped answering before it said whether the card started, so it "
                          f"may have: press Send again on this same form to check. ssh said: {outcome.reason}")
    if answer is None:
        raise SendFailed(_not_reached(target, outcome))
    if not answer["ok"]:
        logger.warning("Send to %s on %s: %s", target.id, outcome.host, _one_line(answer.get("code"), 40))
        if answer.get("code") in UNKNOWN_CODES:
            raise SendUnknown(_sentence(answer, target))
        if answer.get("code") == NOT_STARTED_CODE:
            raise NotStarted(_sentence(answer, target))
        raise SendFailed(_sentence(answer, target))
    _remember(target, True, "Reachable")
    return _started(answer, outcome.host)


def _started(answer: dict, host: str) -> Started:
    """A launcher's answer that a run started, as the dashboard keeps it."""
    return Started(ref=_one_line(answer.get("ref"), 120), host=host, log=_one_line(answer.get("log"), 1024),
                   again=answer.get("again") is True, warning=_one_line(answer.get("warning"), SENTENCE_CHARS))


# ---------- query ----------

def query(target: SendTarget, *, send_id: str) -> Started:
    """Check again: what the send *send_id* did on *target*, read from the
    launcher's record of it there (send_launcher.query), which starts and
    removes nothing. Blocking. Returns what that send started; raises
    NotStarted when its record shows it never started anything (the
    launcher closed it there before it said so: nothing of it starts after),
    and SendFailed for any other answer or none (SendUnknown when the
    launcher says it may have started), which says nothing of that send. As
    a probe, it tries the next host whenever ssh failed: it can't start a
    card twice."""
    if target.kind == "hermes-local":
        raise SendFailed(f"{target.label} runs here: it isn't asked over ssh.")
    known = _without_ssh(target)
    if known is not None:
        raise SendFailed(known.text)
    outcome = _reached(target, _encoded(_payload(target, "query", send_id=send_id)), "query", QUERY_DEADLINE_S)
    answer = outcome.answer
    if answer is None and outcome.unreachable:
        _remember(target, False, f"Not reachable: {outcome.reason}")
        raise SendFailed(f"{_where(target)} isn't reachable: {outcome.reason}", unreachable=True)
    if answer is None:
        raise SendFailed(_not_reached(target, outcome))
    if not answer["ok"]:
        logger.warning("Query to %s on %s: %s", target.id, outcome.host, _one_line(answer.get("code"), 40))
        if answer.get("code") == NOT_STARTED_CODE:
            raise NotStarted(_sentence(answer, target))
        if answer.get("code") in UNKNOWN_CODES:
            raise SendUnknown(_sentence(answer, target))
        raise SendFailed(_sentence(answer, target))
    _remember(target, True, "Reachable")
    return _started(answer, outcome.host)
