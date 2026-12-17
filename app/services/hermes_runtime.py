"""Running dashboard scripts under Hermes's own Python.

Some web chat commands need Hermes's code, not its CLI: a gateway RPC
(`/btw`'s `prompt.btw`), a plugin's slash command (`/disk-cleanup`), the
gateway's `/rollback`. scripts/hermes_helper.py does those inside Hermes's
runtime, the way scripts/export_hermes_commands.py exports its registry: the
interpreter, flags and hermes-agent checkout come from the installed `hermes`
launcher (hermes_python_argv), so `hermes update` moving the dependency
environment changes nothing here.

The helper prints one JSON object on stdout; run_helper returns it, or an
error of the same shape ({"ok": False, "error": <code>, "message": <text>})
when the helper could not be run, timed out, or printed no JSON.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
from pathlib import Path

from app.agent_context import require_local
from app.services import hermes_command_catalog as catalog

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HELPER_SCRIPT = PROJECT_ROOT / "scripts" / "hermes_helper.py"
# The most of the helper's stdout read (its JSON answer), and of its stderr
# kept for a failure's message (import-time chatter; the end says why).
STDOUT_LIMIT = 4 * 1024 * 1024
STDERR_KEPT = 2000
_CHUNK = 65536


def hermes_python_argv(script: Path) -> list[str] | None:
    """The argv that runs *script* under Hermes's interpreter, as the
    installed `hermes` launcher runs Hermes: its Python and flags (-I), then
    the script, then `--hermes-agent <checkout>` when the launcher names one
    (the script repeats the launcher's sys.path insert and `import
    hermes_bootstrap`). None when the launcher can't be read or isn't one
    this understands.

    TODO(integration with C-core): this reuses the catalog's launcher parsing
    (`_registry_export_command`, which builds the same argv for the exporter)
    by swapping the exporter's path for *script*. Once the branches merge,
    the catalog can expose this as its own public helper and both use it."""
    try:
        argv = catalog._registry_export_command()
    except catalog.RegistryUnavailable:
        return None
    exporter = str(catalog.EXPORT_SCRIPT)
    if exporter not in argv:
        return None
    index = argv.index(exporter)
    return [*argv[:index], str(script), *argv[index + 1:]]


def _failure(code: str, message: str) -> dict:
    return {"ok": False, "error": code, "message": message}


async def _read_all(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
    """Up to *limit* bytes of *stream*, read to its end; and whether more came."""
    data, over = bytearray(), False
    while chunk := await stream.read(_CHUNK):
        if len(data) + len(chunk) > limit:
            data.extend(chunk[:limit - len(data)])
            over = True
            continue  # drained, so the helper never blocks on a full pipe
        data.extend(chunk)
    return bytes(data), over


async def _read_tail(stream: asyncio.StreamReader, keep: int) -> bytes:
    """The last *keep* bytes of *stream*, read to its end."""
    tail = b""
    while chunk := await stream.read(_CHUNK):
        tail = (tail + chunk)[-keep:]
    return tail


def _kill(process: asyncio.subprocess.Process) -> None:
    """Kill the helper and anything it started (its own session)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()


def _answer(stdout: bytes) -> dict | None:
    """The helper's JSON object: its last non-empty stdout line."""
    for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
        if line.strip():
            try:
                value = json.loads(line)
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


async def _write_stdin(stdin: asyncio.StreamWriter | None, data: bytes) -> None:
    """Hand the helper its free text and close its stdin; a helper that
    exited before reading it says so in its answer."""
    if stdin is None:
        return
    try:
        if data:
            stdin.write(data)
            await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stdin.close()


async def run_helper(verb: str, args: list[str], timeout: float, stdin_text: str | None = None) -> dict:
    """Run `scripts/hermes_helper.py <verb> <args…>` under Hermes's Python
    (no shell; its own session) and return the JSON object it prints. *args*
    are fixed tokens and ids only: free text (a question, a command's
    arguments) is *stdin_text*, written to the helper's stdin, since argv is
    visible to anyone on the machine (`ps`). Without it stdin is closed.
    Past *timeout* seconds, or when the caller is cancelled, the helper is
    killed. Only for the local agent: a mirror's Hermes is not on this
    machine."""
    require_local("Hermes's runtime")
    argv = await asyncio.to_thread(hermes_python_argv, HELPER_SCRIPT)
    if argv is None:
        return _failure("hermes_unavailable", "The dashboard couldn't find Hermes's Python from the `hermes` launcher.")
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, verb, *args,
            stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return _failure("hermes_unavailable", f"Hermes's Python could not start: {exc.strerror or exc}")
    data = (stdin_text or "").encode("utf-8")
    reading = asyncio.gather(_read_all(process.stdout, STDOUT_LIMIT), _read_tail(process.stderr, STDERR_KEPT),
                             process.wait(), _write_stdin(process.stdin, data))
    try:
        (stdout, over), stderr, returncode, _ = await asyncio.wait_for(reading, timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as stopped:
        _kill(process)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(process.wait()), 5)
        if isinstance(stopped, asyncio.CancelledError):
            raise
        return _failure("timeout", f"Hermes didn't answer within {timeout:g} seconds.")
    answer = None if over else _answer(stdout)
    if answer is not None:
        return answer
    detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
    why = detail[-1] if detail else f"exit status {returncode}"
    if over:
        why = "its answer was too long"
    return _failure("helper_failed", f"Hermes's helper gave no answer ({why[:300]}).")
