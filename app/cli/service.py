"""`service`: run the dashboard in the background, as a systemd user unit on
Linux or a launchd agent on macOS.

Both run `<checkout>/.venv/bin/python -m app serve` from the checkout, which
waits for its own address (no ExecStartPre `ip addr` wait, which only worked
on Linux) and stops with uvicorn's graceful-shutdown limit. install refuses to
replace a different file already at its path unless told to (--force): a
unit someone wrote by hand under the default name stays theirs.

Every systemctl, launchctl, journalctl and tail goes through run_command,
which the tests replace.
"""
import difflib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import unescape

from app import settings as app_settings
from app.cli import DEFAULT_WAIT_S, REPO_ROOT

LINUX, MACOS = "linux", "darwin"
DEFAULT_NAME = {LINUX: "hermes-os-dashboard", MACOS: "com.hermes-os.dashboard"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]*$")
LOG_FILE_NAME = "dashboard.log"
# serve waits up to DEFAULT_WAIT_S for its address; some more to start after it.
TIMEOUT_START_S = DEFAULT_WAIT_S + 30
RESTART_DELAY_S = 5
# The environment the service is given: each only when the installing shell
# sets it to something other than what it would be without it.
PATH_VARIABLES = (
    (app_settings.HERMES_HOME_ENV, app_settings.hermes_home),
    (app_settings.DATA_DIR_ENV, app_settings.data_dir),
    (app_settings.CONFIG_ENV, app_settings.settings_path),
)
VALUE_VARIABLES = (
    (app_settings.HOST_ENV, lambda settings: settings.server.host),
    (app_settings.PORT_ENV, lambda settings: str(settings.server.port)),
    (app_settings.HERMES_BIN_ENV, lambda settings: settings.hermes.bin),
)
# The PATH a service starts with, instead of the installing shell's: launchd's,
# and systemd's default (systemd.exec(5); a distribution may add to it).
SERVICE_PATH = {
    LINUX: "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    MACOS: "/usr/bin:/bin:/usr/sbin:/sbin",
}
# Where Hermes was found, as the service's file holds it.
FOUND_LINE = {
    LINUX: re.compile(rf'^Environment="{app_settings.HERMES_FOUND_ENV}=(.*)"\n', re.MULTILINE),
    MACOS: re.compile(rf"\t\t<key>{app_settings.HERMES_FOUND_ENV}</key>\n\t\t<string>(.*)</string>\n"),
}


def run_command(argv: list[str]) -> int:
    """Run one systemctl, launchctl, journalctl or tail, its output shown as
    it comes: the one place this module starts a program."""
    try:
        return subprocess.run(argv).returncode
    except FileNotFoundError:
        print(f"{argv[0]} was not found on this machine.", file=sys.stderr)
        return 127


def _run(argv: list[str]) -> int:
    print(f"$ {shlex.join(argv)}", flush=True)
    return run_command(argv)


def system_of(platform: str) -> str | None:
    if platform.startswith("linux"):
        return LINUX
    if platform == "darwin":
        return MACOS
    return None


def _hermes_program(env) -> str | None:
    """The Hermes program a dashboard with the environment *env* starts, None
    when there is none to start."""
    env = {"PATH": "", **env}
    return shutil.which(app_settings.hermes_bin(app_settings.load(environ=env), env), path=env["PATH"])


def _shells_hermes(env) -> str | None:
    """The Hermes program the installing shell finds, None when there is none.
    A shell the service started (Hermes's terminal, say) also has where an
    earlier install found one. That counts only when its own PATH has none: a
    newer Hermes may be first on it by now."""
    earlier = os.path.basename(env.get(app_settings.HERMES_FOUND_ENV, ""))
    if earlier and shutil.which(earlier, path=env.get("PATH", "")):
        env = {key: value for key, value in env.items() if key != app_settings.HERMES_FOUND_ENV}
    return _hermes_program(env)


def service_environment(environ=None, system: str = MACOS if sys.platform == "darwin" else LINUX) -> dict[str, str]:
    """HERMES_HOME, the data folder and the settings file, for the ones the
    installing shell moves from where they would be without it; then the
    address, the port and the Hermes program, for the ones it changes from
    what the settings file gives (a port that isn't one changes nothing);
    then where it finds the Hermes program, unless the service, which has
    another PATH, finds the same one by itself."""
    env = os.environ if environ is None else environ
    carried = {}
    for variable, where in PATH_VARIABLES:
        if not env.get(variable):
            continue
        without = {key: value for key, value in env.items() if key != variable}
        if where(env) != where(without):
            carried[variable] = os.path.abspath(env[variable])
    for variable, value_of in VALUE_VARIABLES:
        if not env.get(variable):
            continue
        value = value_of(app_settings.load(environ=env))
        if value == value_of(app_settings.load(environ={k: v for k, v in env.items() if k != variable})):
            continue
        if variable == app_settings.HERMES_BIN_ENV and "/" in value:
            value = os.path.abspath(os.path.expanduser(value))
        carried[variable] = value
    found = app_settings.HERMES_FOUND_ENV
    by_itself = {key: value for key, value in env.items() if key != found}
    here, there = _shells_hermes(env), _hermes_program({**by_itself, "PATH": SERVICE_PATH[system]})
    # The same file can have two names: /bin is often a link to /usr/bin.
    if here and (there is None or os.path.realpath(there) != os.path.realpath(here)):
        carried[found] = os.path.abspath(here)
    return carried


def service_file(system: str, name: str) -> Path:
    if system == LINUX:
        return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"
    return Path.home() / "Library" / "LaunchAgents" / f"{name}.plist"


def log_file(environ=None) -> Path:
    """Where the launchd agent's output goes (systemd's goes to the journal)."""
    return app_settings.data_dir(environ) / "logs" / LOG_FILE_NAME


def _python(repo: Path) -> Path:
    return repo / ".venv" / "bin" / "python"


def _exec_word(word: str) -> str:
    """One word of ExecStart=: % and $ escaped (systemd expands them), quoted
    when it holds a space, a quote or a backslash."""
    word = word.replace("%", "%%").replace("$", "$$")
    if word and not re.search(r"[\s\"'\\;]", word):
        return word
    return '"' + word.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _environment_line(variable: str, value: str) -> str:
    text = f"{variable}={value}".replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'Environment="{text}"'


def systemd_unit(name: str, repo: Path, environment: dict[str, str]) -> str:
    exec_start = " ".join(_exec_word(word) for word in (str(_python(repo)), "-m", "app", "serve"))
    lines = [
        "[Unit]",
        "Description=Hermes OS Dashboard",
        "# Written by `hermes-dashboard service install`. No After=network-online.target:",
        "# a user manager has no such target. serve waits for its own address.",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={str(repo).replace('%', '%%')}",
        *(_environment_line(variable, value) for variable, value in environment.items()),
        f"ExecStart={exec_start}",
        f"# serve waits up to {DEFAULT_WAIT_S} seconds for its address (a VPN's can appear after login), then",
        "# exits, and Restart= tries again. It stops within uvicorn's 5-second graceful shutdown.",
        f"TimeoutStartSec={TIMEOUT_START_S}",
        "Restart=always",
        f"RestartSec={RESTART_DELAY_S}",
        "# Output goes to the journal:",
        f"#   journalctl --user -u {name} -f",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def launchd_plist(label: str, repo: Path, environment: dict[str, str], output: Path) -> str:
    job = {
        "Label": label,
        "ProgramArguments": [str(_python(repo)), "-m", "app", "serve"],
        "WorkingDirectory": str(repo),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(output),
        "StandardErrorPath": str(output),
    }
    if environment:
        job["EnvironmentVariables"] = dict(environment)
    return plistlib.dumps(job).decode("utf-8")


def render(system: str, name: str, repo: Path = REPO_ROOT, environ=None) -> str:
    """The file install writes, for the installing shell's environment. A
    shell that finds no Hermes (an update over ssh, say, with a shorter PATH)
    knows no better than the file that is there: the service keeps the one it
    has."""
    env = os.environ if environ is None else environ
    environment = service_environment(env, system)
    if _shells_hermes(env) is None:
        environment.update(_found_before(system, name))
    if system == LINUX:
        return systemd_unit(name, repo, environment)
    return launchd_plist(name, repo, environment, log_file(environ))


def _apart_from_found(system: str, text: str) -> str:
    """An installed file's text without where Hermes was found. That is
    install's own note, another one in another shell or once Hermes has
    moved, so it doesn't tell whose file it is."""
    text = FOUND_LINE[system].sub("", text)
    return text.replace("\t<key>EnvironmentVariables</key>\n\t<dict>\n\t</dict>\n", "")


def _found_before(system: str, name: str) -> dict[str, str]:
    """Where the file that is there says Hermes was found, as its variable;
    {} when it doesn't say, or can't be read."""
    try:
        line = FOUND_LINE[system].search(_read(service_file(system, name)) or "")
    except OSError:
        return {}
    if line is None:
        return {}
    # The value as _environment_line and plistlib escaped it.
    value = re.sub(r"\\(.)", r"\1", line[1]).replace("%%", "%") if system == LINUX else unescape(line[1])
    return {app_settings.HERMES_FOUND_ENV: value}


def _difference(path: Path, there: str, wanted: str) -> str:
    return "".join(difflib.unified_diff(
        there.splitlines(keepends=True), wanted.splitlines(keepends=True),
        fromfile=f"{path} (there now)", tofile="what install would write",
    ))


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _same_command(name: str, system: str, action: str) -> str:
    named = "" if name == DEFAULT_NAME[system] else f" --name {shlex.quote(name)}"
    return f"hermes-dashboard service {action}{named}"


def install(system: str, name: str, force: bool, repo: Path) -> int:
    path = service_file(system, name)
    wanted = render(system, name, repo)
    if not _python(repo).exists():
        print(f"No Python environment at {repo / '.venv'}: create it first with `uv sync` in {repo}.", file=sys.stderr)
        return 1
    there = _read(path)
    own = there is not None and _apart_from_found(system, there) == _apart_from_found(system, wanted)
    if there is not None and not own and not force:
        print(f"A different file is already at {path}. The difference:\n", file=sys.stderr)
        print(_difference(path, there, wanted), file=sys.stderr)
        print(f"Nothing was changed. To replace it, run `{_same_command(name, system, 'install')} --force`.",
              file=sys.stderr)
        return 1
    if there == wanted:
        print(f"{path} is already this file.")
    else:
        print(f"{'Replacing' if there is not None else 'Writing'} {path}")
        _write(path, wanted)
    if system == LINUX:
        unit = f"{name}.service"
        commands = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", unit],
                    ["systemctl", "--user", "restart", unit]]
    else:
        # launchd won't start a job whose log file's folder isn't there.
        log_file().parent.mkdir(parents=True, exist_ok=True)
        if there is not None:
            # Loaded from the file that was there: out first, then in again as it is now.
            _run(["launchctl", "bootout", f"{_domain()}/{name}"])
        commands = [["launchctl", "enable", f"{_domain()}/{name}"], ["launchctl", "bootstrap", _domain(), str(path)]]
    for argv in commands:
        code = _run(argv)
        if code:
            print(f"`{shlex.join(argv)}` failed (exit {code}): {path} is written but the service may not run.",
                  file=sys.stderr)
            return code
    print(f"Installed and started. See how it is with `{_same_command(name, system, 'status')}`.")
    found = service_environment(system=system).get(app_settings.HERMES_FOUND_ENV)
    if found:
        print(f"It runs the Hermes this shell finds, {found}. "
              f"If you move it, run `{_same_command(name, system, 'install')}` again.")
    if system == LINUX:
        print("To keep it running after you log out, and start it at boot: loginctl enable-linger $USER")
    return 0


def uninstall(system: str, name: str, force: bool, repo: Path) -> int:
    path = service_file(system, name)
    there = _read(path)
    if there is None:
        print(f"Nothing to remove: there is no {path}.")
        return 0
    wanted = render(system, name, repo)
    if _apart_from_found(system, there) != _apart_from_found(system, wanted) and not force:
        print(f"{path} is not the file install would write here, so it may not be this dashboard's. "
              "The difference:\n", file=sys.stderr)
        print(_difference(path, there, wanted), file=sys.stderr)
        print(f"Nothing was changed. To stop it and remove it anyway, run "
              f"`{_same_command(name, system, 'uninstall')} --force`.", file=sys.stderr)
        return 1
    if system == LINUX:
        code = _run(["systemctl", "--user", "disable", "--now", f"{name}.service"])
        if code:
            print(f"It could not be stopped (exit {code}), so {path} stays.", file=sys.stderr)
            return code
    else:
        # Fails when it isn't loaded, which is fine: it is to be gone either way.
        _run(["launchctl", "bootout", f"{_domain()}/{name}"])
    path.unlink()
    print(f"Removed {path}")
    if system == LINUX:
        _run(["systemctl", "--user", "daemon-reload"])
    return 0


def status(system: str, name: str) -> int:
    path = service_file(system, name)
    if not path.exists():
        print(f"Not installed: there is no {path}.")
        return 1
    print(f"Installed: {path}")
    if system == LINUX:
        return _run(["systemctl", "--user", "status", f"{name}.service", "--no-pager"])
    return _run(["launchctl", "print", f"{_domain()}/{name}"])


def restart(system: str, name: str) -> int:
    path = service_file(system, name)
    if not path.exists():
        print(f"Not installed: there is no {path}. Install it with `{_same_command(name, system, 'install')}`.",
              file=sys.stderr)
        return 1
    if system == LINUX:
        return _run(["systemctl", "--user", "restart", f"{name}.service"])
    return _run(["launchctl", "kickstart", "-k", f"{_domain()}/{name}"])


def logs(system: str, name: str) -> int:
    if system == LINUX:
        argv = ["journalctl", "--user", "-u", f"{name}.service", "-f"]
    else:
        argv = ["tail", "-n", "100", "-f", str(log_file())]
    print(f"Following the logs (Ctrl-C to stop) with: {shlex.join(argv)}", flush=True)
    return run_command(argv)


def main(action: str, *, name: str | None = None, force: bool = False, platform: str = sys.platform,
         repo: Path = REPO_ROOT) -> int:
    system = system_of(platform)
    if system is None:
        print(f"A background service is supported on Linux (systemd) and macOS (launchd), not on {platform}. "
              "Run `hermes-dashboard serve` yourself instead.", file=sys.stderr)
        return 1
    name = name or DEFAULT_NAME[system]
    if not NAME_RE.match(name):
        print(f"{name!r} can't be a service name: use letters, digits, '.', '-', '_' and '@'.", file=sys.stderr)
        return 2
    if action == "show":
        print(f"# What install would write to {service_file(system, name)}:", file=sys.stderr)
        print(render(system, name, repo), end="")
        return 0
    if action == "install":
        return install(system, name, force, repo)
    if action == "uninstall":
        return uninstall(system, name, force, repo)
    if action == "status":
        return status(system, name)
    if action == "restart":
        return restart(system, name)
    return logs(system, name)
