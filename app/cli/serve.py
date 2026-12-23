"""`serve`: wait for the address, then run uvicorn as the hand-written unit file did.

That unit waited for its VPN address with `ip addr` in ExecStartPre, because
binding before the address was up failed with EADDRNOTAVAIL (Errno 99 on
Linux), and that wait only worked on Linux. serve does it itself, on any
system, by trying to bind: "address not available" is waited out, "address
already in use" fails at once.
"""
import contextlib
import errno
import ipaddress
import socket
import sys
import time
from collections.abc import Callable

from app import settings as app_settings

APP = "app.main:app"
# On stop, uvicorn first waits for open connections, and a /chat/stream SSE
# stays open until its chat turn ends: a restart left the port closed for the
# rest of the turn. After this many seconds it cancels what is left and exits.
GRACEFUL_SHUTDOWN_S = 5
RETRY_EVERY_S = 1.0
LOOPBACK_NAMES = ("localhost",)


def tell(text: str) -> None:
    """Print a line on stderr, which is a service's log. One that can't be
    written (the disk is full, nobody reads the pipe any more) is lost: what
    serve has to say never stops it."""
    with contextlib.suppress(OSError):
        print(text, file=sys.stderr, flush=True)


def is_loopback(host: str) -> bool:
    """Whether *host* is only reachable from this machine. A name other than
    localhost could be anything, so it is not."""
    if host.lower() in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def open_access_warning(host: str, settings: app_settings.Settings) -> str | None:
    """The warning for listening beyond this machine with no sign-in, or None."""
    if is_loopback(host) or settings.server.trusted_network:
        return None
    return (
        f"Warning: the dashboard listens on {host}, beyond this machine, and has no sign-in yet: anyone who "
        f"can reach that address can use it, read your chats and run your agent. If only you can reach it "
        f"(a private network such as Tailscale), set server.trusted_network: true in "
        f"{app_settings.settings_path()} to say so."
    )


def old_agent_id_warning(settings: app_settings.Settings) -> str | None:
    """What `doctor` says of Board cards under an agent id nothing lists, as
    after agent.id was changed, or None."""
    from app.cli import doctor  # here: it imports this module

    try:
        found = doctor.check_board_ids(settings, timeout=0)
    except Exception:
        return None  # only advice: nothing about it may stop the start
    return f"Warning: {found[0]['message']} {found[0]['fix']}" if found else None


def try_bind(host: str, port: int, socket_factory: Callable = socket.socket) -> OSError | None:
    """Bind a socket to (host, port) as uvicorn will, then let it go: None when
    that works, else the error. SO_REUSEADDR as uvicorn's (asyncio's)
    listener sets it, so a restart's connections in TIME_WAIT don't read as
    the port being in use."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        sock = socket_factory(family, socket.SOCK_STREAM)
    except OSError as error:
        return error
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as error:
        return error
    except (OverflowError, TypeError, ValueError) as error:
        # bind() raises these, not an OSError, for a port outside 0-65535 or a
        # host it can't encode (a null character in it, say): to the callers
        # they are one more reason it can't listen there.
        return OSError(None, str(error))
    finally:
        sock.close()
    return None


def in_use_message(host: str, port: int) -> str:
    return (
        f"Port {port} on {host} is already in use: is the dashboard already running? Stop the program "
        f"using it, or choose another port with --port or server.port in {app_settings.settings_path()}."
    )


def not_available_message(host: str, waited: float) -> str:
    return (
        f"The address {host} is not on this machine (waited {waited:g} seconds). Start the network it "
        f"belongs to (a VPN such as Tailscale), or listen on another address with --host or server.host "
        f"in {app_settings.settings_path()}."
    )


def wait_for_address(
    host: str, port: int, wait: float, *, socket_factory: Callable = socket.socket,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
    say: Callable[[str], None] = tell,
) -> str | None:
    """Wait until (host, port) can be bound, up to *wait* seconds: None when
    it can, else what is wrong, in a sentence. A VPN address can appear after
    login, so "not available" is tried again every second; a port in use, or
    any other error, is not."""
    deadline = clock() + wait
    said_waiting = False
    while True:
        error = try_bind(host, port, socket_factory)
        if error is None:
            return None
        if isinstance(error, socket.gaierror):
            return f"Can't find the address {host}: {error.strerror or error}."
        if error.errno == errno.EADDRINUSE:
            return in_use_message(host, port)
        if error.errno != errno.EADDRNOTAVAIL:
            return f"Can't listen on {host} port {port}: {error.strerror or error}."
        if clock() >= deadline:
            return not_available_message(host, wait)
        if not said_waiting:
            say(f"Waiting for the address {host} to appear on this machine (up to {wait:g} seconds)...")
            said_waiting = True
        sleep(RETRY_EVERY_S)


def run_uvicorn(host: str, port: int) -> None:
    """uvicorn as `uvicorn app.main:app --host H --port P
    --timeout-graceful-shutdown 5` runs it: the app as an import string, so
    uvicorn sets up its logging first and app.main's (app/logging_config.py)
    then replaces it as the app is imported, as from the command line."""
    import uvicorn

    uvicorn.run(APP, host=host, port=port, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)


def serve(host: str | None, port: int | None, wait: float, **waiting) -> int:
    settings = app_settings.current()
    host = host or settings.server.host
    port = port or settings.server.port
    # A setting app.settings could not use kept its default (a port that is no
    # port, say): say so here, since the dashboard starts all the same.
    for problem in settings.problems:
        tell(f"Settings: {problem}")
    for warning in (old_agent_id_warning(settings), open_access_warning(host, settings)):
        if warning:
            tell(warning)
    problem = wait_for_address(host, port, wait, **waiting)
    if problem:
        tell(problem)
        return 1
    run_uvicorn(host, port)
    return 0
