"""Subprocess wrappers around the real `hermes` CLI: read-only subcommands,
`config set` (set_config), and commands that run as long as their work does
(start_hermes)."""
import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable

from app import settings
from app.agent_context import require_local
from app.config import load_config_yaml

logger = logging.getLogger(__name__)

# The `hermes` program: dashboard.yaml's hermes.bin, else the one a service was
# told of or the one on PATH, else ~/.local/bin/hermes (app.settings.hermes_bin).
HERMES_BIN = settings.hermes_bin()

# `hermes config set` rewrites the whole config.yaml (it reads the file, changes
# one key and writes it all back), so two at once could each write back the
# other's old value: a Model and a Reasoning-effort save made together lost one
# of the two, and both cards said "saved". The dashboard runs one at a time.
_config_set_lock = threading.Lock()

# While an update still owes a restart, every Hermes v0.23 CLI start but
# `update` prints these notices on stderr (update_cmd_fleet.py
# _warn_pending_fleet_restart, update_serve_obligations.py
# warn_pending_manual_serves): about Hermes's own web dashboard or gateways,
# never why the command failed. A failure quoted stderr's first 500
# characters, so `cron pause` said "⚠ dashboard [default] pid 555377: unit
# restart still pending…" while its reason ("Failed to pause job: …") was on
# stdout. A notice is its ⚠ line and the indented lines Hermes prints under it.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_RESTART_NOTICE_RE = re.compile(
    r"⚠ (?:A previous `hermes update` pulled new code but did not restart running gateways\."
    r"|\S+ \[[^\]]*\] pid \S+: (?:unit|manual) restart (?:still pending|reminder could not be saved)"
    r"|Manual serve restart reminder could not be verified: )"
)
_RESTART_NOTICE_DETAIL_RE = re.compile(
    r"Gateways may still be serving pre-update modules|Run `hermes update` or `hermes gateway restart`\.$"
    r"|Restart its unit: |Ask its owner to relaunch |This host could not read the process creation time"
)


def without_restart_notices(text: str) -> str:
    """The CLI's output without Hermes's pending-restart notices (above)."""
    kept, in_notice = [], False
    for line in text.splitlines():
        plain = _ANSI_RE.sub("", line).strip()
        if _RESTART_NOTICE_RE.match(plain):
            in_notice = True
            continue
        if in_notice and line[:1].isspace() and _RESTART_NOTICE_DETAIL_RE.match(plain):
            continue
        in_notice = False
        kept.append(line)
    return "\n".join(kept)


class HermesCommandFailed(RuntimeError):
    """A CLI command start_hermes waited for exited non-zero: run_hermes's
    error, plus what it printed (*output*, notices left out), which can
    still say what happened (a `cron run` that ran and failed exits 1)."""

    def __init__(self, message: str, output: str):
        super().__init__(message)
        self.output = output


class HermesStopped(RuntimeError):
    """A CLI run_hermes stopped because its *stop* gave a reason (*reason*):
    the CLI and everything it started were killed."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def _failure(command: str, returncode: int, *outputs: str) -> str:
    """A failed command's error: what it printed, notices left out, told by
    its end (output_tail), where Hermes says what went wrong. Hermes prints
    most refusals on stdout (`Failed to pause job: …`), crashes on stderr."""
    text = "\n".join(part for part in (without_restart_notices(o).strip() for o in outputs) if part)
    return f"{command} failed (exit {returncode}): {output_tail(text, 500)}"


def run_hermes(
    *args: str, timeout: int = 10, extra_env: dict[str, str] | None = None,
    stop: Callable[[], str | None] | None = None, poll_s: float = 1,
) -> str:
    """Run the CLI and return stdout. Every failure surfaces as RuntimeError
    (missing binary, timeout, non-zero exit) so callers need one except clause.
    A non-zero exit's error carries stdout and stderr (_failure).
    *extra_env* is set over the dashboard's own environment for this run.
    *stop*, if given, is asked every *poll_s* seconds while the CLI runs (in
    the caller's thread) and returns a reason to stop it, or None: the CLI
    and everything it started are killed (_run_watched), HermesStopped.
    Only for the local agent: the CLI here is not a mirror's Hermes."""
    require_local("The Hermes CLI")
    command = f"hermes {' '.join(args)}"
    if stop is not None:
        return _run_watched(command, [HERMES_BIN, *args], timeout,
                            {**os.environ, **extra_env} if extra_env else None, stop, poll_s)
    try:
        result = subprocess.run(
            [HERMES_BIN, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **extra_env} if extra_env else None,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{command} timed out after {timeout}s") from e
    except OSError as e:
        raise RuntimeError(f"{command} could not start: {e.strerror or e}") from e
    if result.returncode != 0:
        raise RuntimeError(_failure(command, result.returncode, result.stdout or "", result.stderr or ""))
    return result.stdout


def _run_watched(
    command: str, argv: list[str], timeout: int, env: dict[str, str] | None,
    stop: Callable[[], str | None], poll_s: float,
) -> str:
    """run_hermes with *stop*: what subprocess.run does (both streams read
    together, so neither fills its pipe and stalls the CLI; the same
    errors), with *stop* asked between reads. The CLI runs in a session of
    its own, as start_hermes's does: `hermes` can be a launcher, and what it
    started is killed with it when it is stopped or times out (_end_session)."""
    try:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                                   start_new_session=True)
    except OSError as e:
        raise RuntimeError(f"{command} could not start: {e.strerror or e}") from e
    deadline = time.monotonic() + timeout
    with process:
        try:
            while True:
                # Retried after a timeout, communicate loses none of the output.
                try:
                    stdout, stderr = process.communicate(timeout=max(0, min(poll_s, deadline - time.monotonic())))
                    break
                except subprocess.TimeoutExpired as e:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"{command} timed out after {timeout}s") from e
                reason = stop()
                if reason is not None:
                    raise HermesStopped(f"{command} was stopped: {reason}", reason)
        except BaseException:
            _end_session(process)
            raise
    if process.returncode != 0:
        raise RuntimeError(_failure(command, process.returncode, stdout or "", stderr or ""))
    return stdout


def _end_session(process: subprocess.Popen) -> None:
    """Kill *process* and every process in its session's group (a launcher's
    child too, which would outlive it and write on), then reap it. Only one
    not reaped yet is signalled: until then its pid is its group's, and no
    other process can have taken it."""
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # all gone (macOS says EPERM to a group of zombies)
    process.wait()


def start_hermes(
    *args: str, wait_s: float = 5, on_exit: Callable[[str | None], None] | None = None,
    on_output: Callable[[str], None] | None = None,
) -> str | None:
    """Start the CLI for a command that runs as long as its work does, and
    leave it running: `hermes cron run` runs the job to completion (a repo
    scan takes ~14 min), so run_hermes's timeout reported a failure and killed
    the run.

    It gets `wait_s` to exit, so what fails at once (an unknown job, a run
    Hermes refuses) is still reported, as run_hermes's RuntimeError
    (HermesCommandFailed, with what it printed). Hermes prints those on
    stdout, so the error carries both streams. One still
    running then is left to finish: in its own session, so no signal sent to
    the dashboard's process group reaches it, and reaped by a thread when it
    exits, so it doesn't linger as a zombie.

    What the CLI printed when it finished within `wait_s` (a `cron run` that
    Hermes skipped exits 0 at once and says why), without Hermes's
    pending-restart notices, None when it was left running; `on_exit` then
    gets how it ended, from the reaper thread: None, or the error run_hermes
    would have raised. Before a None, `on_output` gets what it printed: a
    `cron run` that was cancelled, or that Hermes only queued, exits 0 too."""
    require_local("The Hermes CLI")
    command = f"hermes {' '.join(args)}"
    # A file, not a pipe: nothing reads a pipe once the request is answered,
    # and a full one stalls the CLI. Unnamed, so nothing is left behind.
    output = tempfile.TemporaryFile()
    try:
        process = subprocess.Popen(
            [HERMES_BIN, *args],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        output.close()
        raise RuntimeError(f"{command} could not start: {e.strerror or e}") from e
    try:
        returncode = process.wait(timeout=wait_s)
    except subprocess.TimeoutExpired:
        threading.Thread(
            target=_reap, args=(process, output, command, on_exit, on_output),
            name=f"hermes-reap:{process.pid}", daemon=True,
        ).start()
        return None
    text = _read_output(output)
    if returncode != 0:
        raise HermesCommandFailed(_failure(command, returncode, text), without_restart_notices(text))
    return without_restart_notices(text)


def _read_output(output) -> str:
    try:
        output.seek(0)
        return output.read().decode("utf-8", errors="replace")
    finally:
        output.close()


def output_tail(text: str, limit: int) -> str:
    """`text` in at most `limit` characters. A longer one keeps its end, in
    whole lines (blank ones dropped) after "… ": a command that runs for long
    prints its progress first and what went wrong last. Cut at a character
    count, a failed `hermes gateway restart` began mid-line in its drain
    progress, and its first 200 characters of that never got to why."""
    text = text.strip()
    if len(text) <= limit:
        return text
    kept, size = [], len("… ")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        size += len(line) + (1 if kept else 0)
        if size > limit:
            break
        kept.append(line)
    if not kept:  # its last line alone is longer: the end of that
        return "…" + text[-(limit - 1):]
    return "… " + "\n".join(reversed(kept))


def _reap(
    process: subprocess.Popen, output, command: str, on_exit: Callable[[str | None], None] | None,
    on_output: Callable[[str], None] | None = None,
) -> None:
    """Wait for a CLI start_hermes left running; log how it ended, since no
    request is waiting for it any more, and tell `on_exit`. A failure is told
    by the end of its output (output_tail), where a long-running command says
    what went wrong; what one that didn't fail printed goes to `on_output`."""
    returncode = process.wait()
    error = _failure(command, returncode, "Its output couldn't be read.") if returncode != 0 else None
    try:
        text = _read_output(output)
        if returncode != 0:
            error = _failure(command, returncode, text)
            logger.warning("%s", error)
        else:
            logger.info("%s finished", command)
            if on_output is not None:
                on_output(without_restart_notices(text))
    except Exception:
        logger.exception("%s ended (exit %s), but its output couldn't be read", command, returncode)
    finally:
        # Whatever became of the output: whoever waits for the end is told.
        if on_exit is not None:
            try:
                on_exit(error)
            except Exception:
                logger.exception("%s: on_exit failed", command)


def set_config(key: str, value: str, saved: Callable[[], bool] | None = None) -> None:
    """Run `hermes config set <key> <value>`, one at a time (see above), and
    drop the cached config.yaml.

    `saved` reads the setting back once the CLI is done, before another set can
    start, and says whether config.yaml holds the new value. If it doesn't
    (something else wrote the file at the same time, or the CLI stored another
    value), RuntimeError: the dashboard says "saved" only for a change that is
    in config.yaml."""
    with _config_set_lock:
        run_hermes("config", "set", key, value)
        load_config_yaml.cache_clear()
        if saved is None or saved():
            return
    command = shlex.join(["hermes", "config", "set", key, value])
    raise RuntimeError(f"{command} ran, but config.yaml doesn't hold the new value")
