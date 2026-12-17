#!/usr/bin/env python3
"""Do one thing inside Hermes's own runtime for the dashboard's web chat, and
print one JSON object on stdout.

Run by app/services/hermes_runtime.run_helper under Hermes's interpreter
(the `hermes` launcher's Python, -I, then `--hermes-agent <checkout>` as for
scripts/export_hermes_commands.py). Verbs:

  gateway-rpc <session_id> <method> [--text-stdin] [--confirm] [--timeout=S]
      Attach to the session on Hermes's RUNNING gateway (session.resume, no
      history), call <method> (prompt.btw, skills.reload, reload.mcp) with
      the text read from stdin, for prompt.btw wait for its btw.complete
      event, then detach (session.detach).
  plugin-command <name> [--args-stdin]
      A plugin's slash command (Hermes's /disk-cleanup), as Hermes runs it,
      with its arguments read from stdin.
  rollback <session_id> list | rollback <session_id> restore <hash> [--all]
      The gateway's /rollback (rollback.list / rollback.restore) on the session.
      restore takes a checkpoint's full hash, as list gives it, and nothing
      else: never a list number or a short hash. The dashboard turns the
      number the user typed into that hash when it asks, and restores what it
      showed; a turn since may have taken a new checkpoint and renumbered them.

Never starts a gateway: the gateway is found by discovery only, and an
endpoint passed to connect_gateway is dialled as-is (connect_gateway() with
none would start one). Free text (a question, a command's arguments) comes
on stdin, never in argv, where `ps` shows it to the machine. Every outcome
is one JSON line: {"ok": true, ...}, or
{"ok": false, "error": <code>, "message": <text>, ...}. A Hermes whose API
differs from the one this was written for (v0.23.2) gets the error
"hermes_api_mismatch" naming what is missing, never a traceback.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import inspect
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# The gateway methods the dashboard calls through gateway-rpc.
GATEWAY_METHODS = frozenset({"prompt.btw", "skills.reload", "reload.mcp"})
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_PLUGIN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
# A checkpoint as restore takes one: its full hash, as rollback.list gives it.
# Hermes would also take a list number or a short hash, but those can name
# another checkpoint by the time it reads them.
_CHECKPOINT_HASH_RE = re.compile(r"[0-9a-f]{40}\Z")
# The most free text read from stdin.
STDIN_LIMIT = 1024 * 1024
# How long the gateway's session.detach may take before the helper leaves anyway.
_DETACH_TIMEOUT_S = 10.0


class Failure(Exception):
    """An outcome to report as {"ok": false, "error": code, ...}."""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": str(self), **self.extra}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: D401 - argparse's hook
        raise Failure("usage", f"hermes_helper: {message}")


def _activate_hermes_runtime(agent_dir: str) -> None:
    """The exporter's bootstrap (scripts/export_hermes_commands.py), loaded by
    path: under -I this script's folder is not on sys.path."""
    exporter = Path(__file__).resolve().with_name("export_hermes_commands.py")
    spec = importlib.util.spec_from_file_location("_dashboard_export_hermes_commands", exporter)
    if spec is None or spec.loader is None:
        raise Failure("helper_broken", f"cannot load {exporter.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._activate_hermes_runtime(agent_dir)


def _api(module: str, *names: str) -> list[Any]:
    """Hermes's *names* from *module*, or Failure("hermes_api_mismatch")."""
    try:
        loaded = __import__(module, fromlist=list(names))
    except Exception as exc:
        raise Failure("hermes_api_mismatch", f"this Hermes has no {module} ({type(exc).__name__}: {exc})") from None
    missing = [name for name in names if not hasattr(loaded, name)]
    if missing:
        raise Failure("hermes_api_mismatch", f"this Hermes's {module} has no {', '.join(missing)}")
    return [getattr(loaded, name) for name in names]


class _Gateway:
    """The client API of Hermes v0.23.2's gateway (hermes_cli/gateway_client.py,
    gateway_runtime.py), looked up once; a mismatch is reported, not raised."""

    def __init__(self) -> None:
        self.connect, self.rpc_error, self.client_error = _api(
            "hermes_cli.gateway_client", "connect_gateway", "GatewayRPCError", "GatewayClientError")
        (self.discover,) = _api("hermes_cli.gateway_runtime", "discover_gateway_endpoint")
        (self.home,) = _api("hermes_constants", "get_hermes_home")

    def endpoint(self):
        """The ready gateway serving this home, by discovery only (never started)."""
        found = self.discover(Path(self.home()).resolve())
        state = str(getattr(found, "state", "") or "unknown")
        endpoint = getattr(found, "endpoint", None)
        if state != "ready" or endpoint is None:
            reason = getattr(found, "reason_code", None)
            raise Failure("no_gateway", f"Hermes's gateway is not running here ({state}"
                          + (f": {reason}" if reason else "") + ").", state=state, reason=reason or "")
        return endpoint


async def _call(client, method: str, timeout: float, **params: Any) -> dict:
    """One RPC, with a longer answer budget where this Hermes takes one."""
    rpc = client.rpc
    with contextlib.suppress(TypeError, ValueError):
        if "_timeout" in inspect.signature(rpc).parameters:
            params["_timeout"] = timeout
    result = await rpc(method, **params)
    return result if isinstance(result, dict) else {"result": result}


async def _side_answer(client, task_id: str, event_type: str) -> dict:
    """The *event_type* event for *task_id* on this connection's session stream."""
    events = getattr(client, "events", None)
    if events is None:
        raise Failure("hermes_api_mismatch", "this Hermes's gateway client has no event queue")
    while True:
        frame = await events.get()
        if isinstance(frame, BaseException):
            raise frame
        params = frame.get("params") if isinstance(frame, dict) else None
        if not isinstance(params, dict) or params.get("type") != event_type:
            continue
        payload = params.get("payload")
        if not isinstance(payload, dict) or payload.get("task_id") != task_id:
            continue
        text = str(payload.get("text") or "")
        if text.startswith("error: "):
            raise Failure("side_failed", text[len("error: "):].strip() or "the side question failed")
        return {"task_id": task_id, "question": str(payload.get("question") or ""), "text": text}


async def _on_session(gateway: _Gateway, session_id: str, work) -> dict:
    """Attach to *session_id* (resume without its history), run work(client,
    sid) with the id Hermes resolved it to, then detach as a viewer leaving."""
    endpoint = gateway.endpoint()
    async with gateway.connect(endpoint) as client:
        resumed = await _call(client, "session.resume", 60, session_id=session_id, omit_messages=True)
        sid = str(resumed.get("session_id") or session_id)
        subscription = resumed.get("subscription_id")
        try:
            return await work(client, sid)
        finally:
            if isinstance(subscription, str) and subscription:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        client.rpc("session.detach", session_id=sid, subscription_id=subscription),
                        _DETACH_TIMEOUT_S,
                    )


async def _gateway_rpc(gateway: _Gateway, args: argparse.Namespace) -> dict:
    method = args.method

    async def work(client, sid: str) -> dict:
        params: dict[str, Any] = {"session_id": sid}
        if args.text is not None:
            params["text"] = args.text
        if args.confirm:
            params["confirm"] = True
        result = await _call(client, method, args.timeout, **params)
        if method != "prompt.btw":
            return {"ok": True, "session_id": sid, "result": result}
        task_id = result.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise Failure("bad_answer", "prompt.btw returned no task id")
        try:
            answer = await asyncio.wait_for(_side_answer(client, task_id, "btw.complete"), args.timeout)
        except asyncio.TimeoutError:
            raise Failure("timeout", f"no answer within {args.timeout:g} seconds", task_id=task_id) from None
        return {"ok": True, "session_id": sid, **answer}

    return await _on_session(gateway, args.session_id, work)


async def _rollback(gateway: _Gateway, args: argparse.Namespace) -> dict:
    """List the session's checkpoints, or restore the one whose full hash
    args.ref is (_validate refused anything else before Hermes was loaded)."""

    async def work(client, sid: str) -> dict:
        if args.action == "list":
            return {"ok": True, "session_id": sid, "result": await _call(client, "rollback.list", 60, session_id=sid)}
        params: dict[str, Any] = {"session_id": sid, "hash": args.ref}
        if args.all:
            params["all"] = True
        return {"ok": True, "session_id": sid, "result": await _call(client, "rollback.restore", 300, **params)}

    return await _on_session(gateway, args.session_id, work)


def _plugin_command(args: argparse.Namespace) -> dict:
    (handler_for,) = _api("hermes_cli.plugins", "get_plugin_command_handler")
    handler = handler_for(args.name)
    if handler is None:
        raise Failure("plugin_missing", f"Hermes has no enabled plugin command /{args.name}")
    output = handler(args.text or "")
    if inspect.isawaitable(output):
        output = asyncio.run(_awaited(output))
    return {"ok": True, "output": "" if output is None else str(output)}


async def _awaited(value):
    return await value


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="hermes_helper.py", description="Dashboard helper run under Hermes's Python.")
    parser.add_argument("--hermes-agent", metavar="DIR", help="hermes-agent checkout to bootstrap first")
    verbs = parser.add_subparsers(dest="verb", required=True, parser_class=_Parser)
    rpc = verbs.add_parser("gateway-rpc")
    rpc.add_argument("session_id")
    rpc.add_argument("method")
    rpc.add_argument("--text-stdin", action="store_true", help="read the method's text from stdin")
    rpc.add_argument("--confirm", action="store_true")
    rpc.add_argument("--timeout", type=float, default=60.0)
    plugin = verbs.add_parser("plugin-command")
    plugin.add_argument("name")
    plugin.add_argument("--args-stdin", action="store_true", help="read the command's arguments from stdin")
    rollback = verbs.add_parser("rollback")
    rollback.add_argument("session_id")
    rollback.add_argument("action", choices=("list", "restore"))
    rollback.add_argument("ref", nargs="?", default="", metavar="hash",
                          help="restore: the checkpoint's full hash, as list gives it")
    rollback.add_argument("--all", action="store_true")
    return parser


def _validate(args: argparse.Namespace) -> None:
    session_id = getattr(args, "session_id", None)
    if session_id is not None and not _SESSION_ID_RE.fullmatch(session_id):
        raise Failure("usage", "hermes_helper: not a session id")
    if args.verb == "gateway-rpc" and args.method not in GATEWAY_METHODS:
        raise Failure("usage", f"hermes_helper: gateway-rpc does not call {args.method}")
    if args.verb == "rollback" and args.action == "restore" and not args.ref:
        raise Failure("usage", "hermes_helper: rollback restore needs the checkpoint's full hash")
    if args.verb == "rollback" and args.ref and not _CHECKPOINT_HASH_RE.fullmatch(args.ref):
        raise Failure("usage", "hermes_helper: not a checkpoint's full hash (restore never takes a list number "
                               "or a short hash)")
    if args.verb == "plugin-command" and not _PLUGIN_NAME_RE.fullmatch(args.name):
        raise Failure("usage", "hermes_helper: not a plugin command name")
    if getattr(args, "timeout", 1.0) <= 0:
        raise Failure("usage", "hermes_helper: --timeout must be positive")


def _stdin_text() -> str:
    """The free text the dashboard wrote to stdin (UTF-8, whatever the locale)."""
    data = sys.stdin.buffer.read(STDIN_LIMIT + 1)
    if len(data) > STDIN_LIMIT:
        raise Failure("usage", "hermes_helper: the text on stdin is too long")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Failure("usage", "hermes_helper: the text on stdin is not UTF-8") from None


def _run(args: argparse.Namespace) -> dict:
    if args.verb == "plugin-command":
        return _plugin_command(args)
    gateway = _Gateway()
    work = _gateway_rpc if args.verb == "gateway-rpc" else _rollback
    try:
        return asyncio.run(work(gateway, args))
    except Failure:
        raise
    except gateway.rpc_error as exc:
        reason = str(exc) or "request_failed"
        unknown = bool(getattr(exc, "unknown_method", False)) or reason == "unknown_method"
        raise Failure("unknown_method" if unknown else "rpc_refused", reason, reason=reason,
                      rpc_code=getattr(exc, "code", None), data=getattr(exc, "data", None) or {}) from None
    except gateway.client_error as exc:
        raise Failure("gateway_unreachable", str(exc) or type(exc).__name__) from None
    except asyncio.TimeoutError:  # an RPC's own answer budget (before OSError: it is one)
        raise Failure("timeout", "Hermes's gateway did not answer in time") from None
    except OSError as exc:
        raise Failure("gateway_unreachable", f"{type(exc).__name__}: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        _validate(args)
        reads_stdin = getattr(args, "text_stdin", False) or getattr(args, "args_stdin", False)
        args.text = _stdin_text() if reads_stdin else None
        # stdout carries only the JSON answer; Hermes's import-time chatter goes to stderr.
        with contextlib.redirect_stdout(sys.stderr):
            if args.hermes_agent:
                _activate_hermes_runtime(args.hermes_agent)
            payload = _run(args)
    except Failure as failure:
        payload = failure.payload()
    except Exception as exc:  # anything else: still one JSON answer, never a traceback
        payload = {"ok": False, "error": "failed", "message": f"{type(exc).__name__}: {exc}"[:500]}
    print(json.dumps(payload, separators=(",", ":"), default=str))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # A plugin or Hermes module may leave a non-daemon thread running: the
    # answer is out, so leave now rather than wait for it.
    os._exit(code)
