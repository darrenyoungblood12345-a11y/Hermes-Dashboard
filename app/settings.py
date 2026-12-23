"""The dashboard's own settings: one YAML file, with a few environment overrides.

Standard library and PyYAML only. app.agent_context, app.config and
app.hermes_cli read this module as they are imported (app.deps and others
later), so it must not import anything else of app.

Where things are (first match wins):
  Hermes home     $HERMES_HOME, else ~/.hermes
  data folder     $HERMES_OS_DASHBOARD_DATA_DIR, else <Hermes home>/dashboard
  settings file   $HERMES_OS_DASHBOARD_CONFIG, else <data folder>/dashboard.yaml

A missing file means every default below. The file is read once, the first
time current() is called: a change takes effect at the next start.

A mistake in the file never stops the dashboard. A key that is unknown or has
the wrong type keeps its default and is listed in Settings.problems, which
`doctor` shows. The person's Hermes agent edits this file, so a typo must cost
one setting, not the whole dashboard.

agent.id is stored on Board cards: after a change to it, the cards posted under
the old id no longer count as the local agent's (`serve` and `doctor` say so).

The file, with its defaults:

    server:
      host: 127.0.0.1        # where the dashboard listens
      port: 5050             # 1 to 65535
      trusted_network: false # true: no sign-in asked beyond this machine
    hermes:
      bin: ""                # "": where `service install` found it, else on PATH, else ~/.local/bin/hermes
      web_ui_url: ""         # Hermes's own web UI (http or https); "": no link shown
    agent:                   # how the local Hermes agent is named on the pages
      id: local              # lowercase letters, digits and "-", starting with a letter
      label: Hermes          # up to 24 characters: "from Hermes" on a Board card
      tag: Main              # up to 4: the narrow tag beside a row ("Used by the Main agent")
      where: this machine    # up to 32: "Hermes on this machine"; "": "the <label>"
    product:
      name: Hermes OS
    modules:
      disabled: []           # module ids that are switched off
      nav_order: []          # module ids, in the order their tabs appear
      labels: {}             # module id -> the name its tab shows
      home_order: []         # Home card ids, in order
      home_hidden: []        # Home card ids that are not shown
      settings: {}           # module id -> that module's own settings
"""
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

import yaml

CONFIG_ENV = "HERMES_OS_DASHBOARD_CONFIG"
DATA_DIR_ENV = "HERMES_OS_DASHBOARD_DATA_DIR"
HERMES_HOME_ENV = "HERMES_HOME"
# One value each, for a service file or a test: they win over the file.
HOST_ENV = "HERMES_OS_DASHBOARD_HOST"
PORT_ENV = "HERMES_OS_DASHBOARD_PORT"
HERMES_BIN_ENV = "HERMES_OS_DASHBOARD_HERMES_BIN"
# No override, and not for a person to set: where the shell `service install`
# ran in found the Hermes program. The service has another PATH (hermes_bin).
HERMES_FOUND_ENV = "HERMES_OS_DASHBOARD_HERMES_FOUND"

SETTINGS_FILE_NAME = "dashboard.yaml"

# The local agent's names follow the rules app/agents.py holds a mirror's to
# (AGENT_ID, LABEL_CHARS, TAG_CHARS, PLACE_CHARS): its id goes in a Board
# card's from/for, and its tag sits in a column four characters wide.
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,23}")
# The Board's ids for the person and for whoever takes a card
# (app/services/board.py YOU, ANYONE): no agent, local or mirror, may use one.
RESERVED_AGENT_IDS = frozenset({"you", "anyone"})
LABEL_CHARS = 24
TAG_CHARS = 4
PLACE_CHARS = 32

_EMPTY: Mapping = MappingProxyType({})


@dataclass(frozen=True)
class Server:
    host: str = "127.0.0.1"
    port: int = 5050
    trusted_network: bool = False


@dataclass(frozen=True)
class Hermes:
    bin: str = ""
    web_ui_url: str = ""


@dataclass(frozen=True)
class LocalAgent:
    id: str = "local"
    label: str = "Hermes"
    tag: str = "Main"
    where: str = "this machine"


@dataclass(frozen=True)
class Product:
    name: str = "Hermes OS"


@dataclass(frozen=True)
class Modules:
    disabled: tuple[str, ...] = ()
    nav_order: tuple[str, ...] = ()
    # default_factory, not a plain default: Python 3.11 refuses an unhashable
    # default in a dataclass, and a mappingproxy is hashable only from 3.12,
    # so on 3.11 (the NUC's) this module did not import at all.
    labels: Mapping[str, str] = field(default_factory=lambda: _EMPTY)
    home_order: tuple[str, ...] = ()
    home_hidden: tuple[str, ...] = ()
    settings: Mapping[str, Mapping] = field(default_factory=lambda: _EMPTY)

    def enabled(self, module_id: str) -> bool:
        return module_id not in self.disabled

    def for_module(self, module_id: str) -> Mapping:
        """That module's own settings ({} when it has none)."""
        return self.settings.get(module_id, _EMPTY)


@dataclass(frozen=True)
class Settings:
    server: Server = field(default_factory=Server)
    hermes: Hermes = field(default_factory=Hermes)
    agent: LocalAgent = field(default_factory=LocalAgent)
    product: Product = field(default_factory=Product)
    modules: Modules = field(default_factory=Modules)
    # The file these came from; None when there was no file.
    source: Path | None = None
    # What was wrong in the file or the environment, one plain sentence each.
    problems: tuple[str, ...] = ()


def hermes_home(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(HERMES_HOME_ENV) or Path.home() / ".hermes")


def data_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(DATA_DIR_ENV) or hermes_home(env) / "dashboard")


def settings_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(CONFIG_ENV) or data_dir(env) / SETTINGS_FILE_NAME)


def _text(value) -> bool:
    return isinstance(value, str)


def _some_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _whole_number(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _port(value) -> bool:
    return _whole_number(value) and 1 <= value <= 65535


def _web_address(value) -> bool:
    """An http(s) address, or "" for none."""
    return isinstance(value, str) and (value == "" or value.startswith(("http://", "https://")))


def _agent_id(value) -> bool:
    return (isinstance(value, str) and AGENT_ID.fullmatch(value) is not None
            and value not in RESERVED_AGENT_IDS)


def _short_text(limit: int, may_be_empty: bool = False):
    """Text of at most *limit* characters that isn't only spaces ("" too if *may_be_empty*)."""
    def fits(value) -> bool:
        if not isinstance(value, str) or len(value) > limit:
            return False
        return bool(value.strip()) or (may_be_empty and value == "")
    return fits


def _flag(value) -> bool:
    return isinstance(value, bool)


def _names(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _name_map(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _settings_map(value) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, dict) for key, item in value.items()
    )


# section -> key -> (is it the right type?, what the type is called in a problem line)
_SHAPE = {
    "server": {
        "host": (_some_text, "text"),
        "port": (_port, "a port number from 1 to 65535"),
        "trusted_network": (_flag, "true or false"),
    },
    "hermes": {"bin": (_text, "text"), "web_ui_url": (_web_address, "an http:// or https:// address")},
    "agent": {
        "id": (_agent_id, "lowercase letters, digits and dashes, starting with a letter (24 at most), "
                          "other than you or anyone"),
        "label": (_short_text(LABEL_CHARS), f"text of 1 to {LABEL_CHARS} characters"),
        "tag": (_short_text(TAG_CHARS), f"text of 1 to {TAG_CHARS} characters"),
        "where": (_short_text(PLACE_CHARS, may_be_empty=True), f"text of up to {PLACE_CHARS} characters"),
    },
    "product": {"name": (_some_text, "text")},
    "modules": {
        "disabled": (_names, "a list of names"),
        "nav_order": (_names, "a list of names"),
        "labels": (_name_map, "names with the text for each"),
        "home_order": (_names, "a list of names"),
        "home_hidden": (_names, "a list of names"),
        "settings": (_settings_map, "module names with the settings for each"),
    },
}
_SECTION_TYPES = {
    "server": Server,
    "hermes": Hermes,
    "agent": LocalAgent,
    "product": Product,
    "modules": Modules,
}


def _frozen(value):
    """Lists as tuples and dicts as read-only maps, so a Settings can't be changed in place."""
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    if isinstance(value, dict):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    return value


def _section(name: str, raw, problems: list[str]):
    """The dataclass for one section of the file, each bad key left at its default."""
    kind = _SECTION_TYPES[name]
    if raw is None:
        return kind()
    if not isinstance(raw, dict):
        problems.append(f"{name}: expected a group of settings, so its defaults are used.")
        return kind()
    kept = {}
    for key, value in raw.items():
        shape = _SHAPE[name].get(key)
        if shape is None:
            problems.append(f"{name}.{key}: not a setting this version knows, so it is ignored.")
            continue
        fits, wanted = shape
        if not fits(value):
            problems.append(f"{name}.{key}: expected {wanted}, so its default is used.")
            continue
        try:
            kept[key] = _frozen(value)
        except RecursionError:  # a YAML anchor used inside itself
            problems.append(f"{name}.{key}: holds itself, so its default is used.")
    return kind(**kept)


def _read(path: Path, problems: list[str]) -> tuple[dict, Path | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except OSError as error:
        problems.append(f"{path} could not be read ({error.strerror or error}), so every default is used.")
        return {}, None
    except UnicodeDecodeError:
        problems.append(f"{path} is not UTF-8 text, so every default is used.")
        return {}, path
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError, AttributeError, LookupError) as error:
        # ValueError: a date that doesn't exist (2026-02-31), say. RecursionError: too deeply nested.
        # AttributeError, LookupError: a tag its value doesn't fit (!!timestamp x, !!bool x, !!int '').
        where = getattr(error, "problem_mark", None)
        line = f" at line {where.line + 1}" if where is not None else ""
        problems.append(f"{path} is not valid YAML{line}, so every default is used.")
        return {}, path
    if data is None:
        return {}, path
    if not isinstance(data, dict):
        problems.append(f"{path} must hold named groups of settings, so every default is used.")
        return {}, path
    return data, path


def _with_environment(server: Server, hermes: Hermes, env: Mapping[str, str], problems: list[str]):
    host = env.get(HOST_ENV) or server.host
    port = server.port
    if env.get(PORT_ENV):
        try:
            asked = int(env[PORT_ENV])
        except ValueError:
            asked = None
        if asked is not None and _port(asked):
            port = asked
        else:
            problems.append(f"{PORT_ENV} is not a port number from 1 to 65535, so the port stays {port}.")
    return (
        Server(host=host, port=port, trusted_network=server.trusted_network),
        Hermes(bin=env.get(HERMES_BIN_ENV) or hermes.bin, web_ui_url=hermes.web_ui_url),
    )


def load(path: Path | None = None, environ: Mapping[str, str] | None = None) -> Settings:
    """The settings in *path* (default: settings_path()), with the environment's
    overrides. Never raises for a bad file: see Settings.problems."""
    env = os.environ if environ is None else environ
    problems: list[str] = []
    data, source = _read(path or settings_path(env), problems)
    for name in data:
        if name not in _SECTION_TYPES:
            problems.append(f"{name}: not a group of settings this version knows, so it is ignored.")
    sections = {name: _section(name, data.get(name), problems) for name in _SECTION_TYPES}
    sections["server"], sections["hermes"] = _with_environment(
        sections["server"], sections["hermes"], env, problems
    )
    return Settings(**sections, source=source, problems=tuple(problems))


_current: Settings | None = None


def current() -> Settings:
    """The settings this process started with (read on first use)."""
    global _current
    if _current is None:
        _current = load()
    return _current


def reload() -> Settings:
    """Read the file again. For the command line and tests: modules that took a
    value at import keep the one they took."""
    global _current
    _current = load()
    return _current


def hermes_bin(settings: Settings | None = None, environ: Mapping[str, str] | None = None) -> str:
    """The `hermes` program to run: the setting, else the one on PATH, else
    where Hermes's installer puts it (a service's PATH often lacks ~/.local/bin).
    A program the setting gives by name, or not at all, is first looked for
    where `service install` found it (HERMES_FOUND_ENV)."""
    env = os.environ if environ is None else environ
    chosen = (settings or current()).hermes.bin
    found = env.get(HERMES_FOUND_ENV, "")
    if os.path.basename(found) == (chosen or "hermes") and shutil.which(found):
        return found
    if chosen:
        return str(Path(chosen).expanduser())
    return shutil.which("hermes", path=env.get("PATH")) or str(Path.home() / ".local" / "bin" / "hermes")
