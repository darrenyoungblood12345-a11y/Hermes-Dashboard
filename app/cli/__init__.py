"""The dashboard's command line: `python -m app <command>`, or bin/hermes-dashboard.

  serve     run the dashboard (waits for its address first)
  doctor    find out what is wrong, changing nothing
  config    where the settings file is, and the settings in effect
  service   run it in the background: a systemd user unit (Linux) or a
            launchd agent (macOS)

Standard library only, besides uvicorn for serve. Each command imports what
it needs when it runs: doctor and config must not import app.config, which
creates the data folder as it is imported.
"""
import argparse
import sys
from pathlib import Path

# The checkout this code runs from: the service runs it from here, with its
# own .venv (installs are a checkout, like Hermes itself).
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_WAIT_S = 120


def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number") from None
    if not 0 < port < 65536:
        raise argparse.ArgumentTypeError(f"{port} is not a port number (1 to 65535)")
    return port


def _seconds(text: str) -> float:
    try:
        seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if seconds < 0:
        raise argparse.ArgumentTypeError("the wait can't be negative")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-dashboard",
        description="The Hermes OS dashboard: run it, check it, install it as a service.",
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    serve = commands.add_parser(
        "serve", help="run the dashboard",
        description="Run the dashboard. Host and port come from the settings file unless given here.",
    )
    serve.add_argument("--host", help="the address to listen on (default: server.host in the settings)")
    serve.add_argument("--port", type=_port, help="the port to listen on (default: server.port in the settings)")
    serve.add_argument(
        "--wait", type=_seconds, default=DEFAULT_WAIT_S, metavar="SECONDS",
        help=f"how long to wait for the address to appear on this machine, as a VPN's can after login "
             f"(default: {DEFAULT_WAIT_S})",
    )

    doctor = commands.add_parser(
        "doctor", help="check the setup and say what to fix",
        description="Check Python, the settings file, Hermes and the address, and say what to fix. "
                    "Changes nothing. Exits 1 if a check fails.",
    )
    doctor.add_argument("--json", action="store_true", help="print the checks as JSON")

    config = commands.add_parser(
        "config", help="the settings file and the settings in effect",
        description="Where the settings file is, and the settings in effect.",
    )
    config_actions = config.add_subparsers(dest="config_action", metavar="<action>", required=True)
    config_actions.add_parser("path", help="print the settings file's path")
    config_actions.add_parser("show", help="print each setting in effect and where it came from")

    service = commands.add_parser(
        "service", help="run the dashboard in the background (systemd on Linux, launchd on macOS)",
        description="Install, check and remove the dashboard as a background service: a systemd user "
                    "unit on Linux, a launchd agent on macOS.",
    )
    service.add_argument(
        "action", choices=("show", "install", "uninstall", "status", "restart", "logs"),
        help="show: print the file install would write; install: write it, enable and start it; "
             "uninstall: stop it and remove that file; status, restart, logs",
    )
    service.add_argument(
        "--name", help="the systemd unit's name (default: hermes-os-dashboard) or the launchd label "
                       "(default: com.hermes-os.dashboard)",
    )
    service.add_argument(
        "--force", action="store_true",
        help="install: replace a different file already there; uninstall: remove one that differs",
    )
    service.add_argument(
        "--platform", choices=("linux", "darwin"),
        help="show only: print the file for this system instead of this machine's",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    try:
        if args.command == "serve":
            from app.cli import serve

            return serve.serve(args.host, args.port, args.wait)
        if args.command == "doctor":
            from app.cli import doctor

            return doctor.main(as_json=args.json)
        if args.command == "config":
            from app.cli import config_command

            return config_command.main(args.config_action)
        from app.cli import service

        if args.platform and args.action != "show":
            parser.error("--platform is only for `service show`")
        return service.main(args.action, name=args.name, force=args.force, platform=args.platform or sys.platform)
    except KeyboardInterrupt:
        return 130
