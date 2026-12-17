"""Hermes's own session list, as `hermes sessions browse` and /resume show it.

The dashboard can't import Hermes (another interpreter and venv), and starting
Hermes's interpreter for each list costs about two seconds of imports. So one
helper process (hermes_sessions_helper.py) keeps Hermes loaded and answers a
list in milliseconds. It starts on first use and again after it dies. Until it
answers, and wherever Hermes isn't installed (the dev harness, tests), callers
get None and use the dashboard's own query instead (sessions.py).
"""
import json
import logging
import os
import select
import subprocess
import threading
import time
from pathlib import Path

from app import db
from app.agent_context import current_agent
from app.config import HERMES_HOME

logger = logging.getLogger(__name__)

HELPER = Path(__file__).with_name("hermes_sessions_helper.py")
# Off in tests (conftest.py): the suite must not read this machine's Hermes.
ENABLED = True
# Importing Hermes takes ~2 s on a small server; a list then takes ~30 ms.
START_TIMEOUT_S = 8.0
REQUEST_TIMEOUT_S = 3.0
# After a failed start, the dashboard's own query serves this long before the
# helper is tried again (Hermes missing, mid-update, or changed its API).
RETRY_AFTER_S = 60.0

_lock = threading.Lock()
_state: dict = {"proc": None, "buffer": b"", "failed_at": None}


def hermes_agent_dir() -> Path:
    return HERMES_HOME / "hermes-agent"


def hermes_python() -> Path | None:
    """The interpreter of Hermes's own venv, None when there is none."""
    root = hermes_agent_dir()
    return next((p for p in (root / ".venv/bin/python", root / "venv/bin/python") if p.exists()), None)


def _stop() -> None:
    proc = _state["proc"]
    _state["proc"], _state["buffer"] = None, b""
    if proc is not None and proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def _read_reply(proc: subprocess.Popen, timeout: float) -> dict | None:
    """The helper's next reply line, None on timeout or once it has exited."""
    deadline = time.monotonic() + timeout
    while b"\n" not in _state["buffer"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        if not ready:
            return None
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            return None
        _state["buffer"] += chunk
    line, _state["buffer"] = _state["buffer"].split(b"\n", 1)
    try:
        return json.loads(line)
    except ValueError:
        return None


def _start() -> subprocess.Popen | None:
    python = hermes_python()
    if python is None:
        return None
    proc = subprocess.Popen(
        [str(python), "-I", str(HELPER), str(hermes_agent_dir()), str(db.STATE_DB_PATH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        # Hermes's own logging: dropped, so a full pipe can never stall it.
        stderr=subprocess.DEVNULL,
        cwd=str(hermes_agent_dir()),
    )
    _state["proc"], _state["buffer"] = proc, b""
    if (_read_reply(proc, START_TIMEOUT_S) or {}).get("ready"):
        return proc
    _stop()
    return None


def list_sessions(limit: int = 30) -> list[dict] | None:
    """Hermes's chat-session list, newest activity first (chain tips, no
    hidden, branch or delegate sessions), or None to use the dashboard's own.
    Always None for a mirror: the helper is one process bound to the local
    agent's state.db, running the local Hermes's code."""
    if not ENABLED or current_agent().is_mirror:
        return None
    with _lock:
        failed_at = _state["failed_at"]
        if failed_at is not None and time.monotonic() - failed_at < RETRY_AFTER_S:
            return None
        try:
            proc = _state["proc"]
            if proc is None or proc.poll() is not None:
                proc = _start()
            if proc is None:
                raise RuntimeError("Hermes's session list helper did not start")
            proc.stdin.write((json.dumps({"limit": limit}) + "\n").encode())
            proc.stdin.flush()
            reply = _read_reply(proc, REQUEST_TIMEOUT_S)
            if reply is None:
                raise RuntimeError("Hermes's session list helper did not answer")
            if "error" in reply:
                raise RuntimeError(reply["error"])
        except (OSError, RuntimeError, ValueError) as exc:
            if _state["failed_at"] is None:
                logger.warning("Listing chat sessions with the dashboard's own query: %s", exc)
            _state["failed_at"] = time.monotonic()
            _stop()
            return None
        _state["failed_at"] = None
        return reply["rows"]
