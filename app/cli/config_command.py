"""`config path` and `config show`: where the settings file is, and what is in effect.

Like doctor, this imports nothing of app that writes (app.config creates the
data folder as it is imported).
"""
import dataclasses
import json
import os
from collections.abc import Mapping
from pathlib import Path

import yaml

from app import settings as app_settings

# The settings an environment variable overrides (app.settings._with_environment).
ENV_FOR = {
    ("server", "host"): app_settings.HOST_ENV,
    ("server", "port"): app_settings.PORT_ENV,
    ("hermes", "bin"): app_settings.HERMES_BIN_ENV,
}
SECTIONS = tuple(
    field.name for field in dataclasses.fields(app_settings.Settings) if field.name not in ("source", "problems")
)


def _plain(value):
    """A setting as JSON would hold it: tuples as lists, read-only maps as dicts."""
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _raw_file(path: Path) -> dict:
    """The file's own groups as written, {} when there is none or it isn't
    YAML groups (load() has said why in its problems)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, ValueError, RecursionError, AttributeError, LookupError):
        return {}
    return data if isinstance(data, dict) else {}


def _source(section: str, key: str, effective, from_file, raw: dict, problems: tuple[str, ...]) -> str:
    """Where a setting's value came from: the environment when it overrode
    the file's, the file when the file sets it and it was taken, else the
    default. An environment variable that sets what the file already says
    reads as the file."""
    variable = ENV_FOR.get((section, key))
    if variable and effective != from_file:
        return f"environment, ${variable}"
    group = raw.get(section)
    rejected = any(problem.startswith(f"{section}.{key}:") for problem in problems)
    if isinstance(group, dict) and key in group and not rejected:
        return "file"
    return "default"


def _path_source(variable: str) -> str:
    return f"environment, ${variable}" if os.environ.get(variable) else "default"


def show_lines() -> list[str]:
    path = app_settings.settings_path()
    settings = app_settings.load()
    from_file = app_settings.load(path, environ={})
    raw = _raw_file(path)
    lines = [
        f"Settings file: {path} ({'there' if path.exists() else 'not there'}; {_path_source(app_settings.CONFIG_ENV)})",
        f"Hermes home:   {app_settings.hermes_home()} ({_path_source(app_settings.HERMES_HOME_ENV)})",
        f"Data folder:   {app_settings.data_dir()} ({_path_source(app_settings.DATA_DIR_ENV)})",
        "",
    ]
    rows = []
    for section in SECTIONS:
        group, file_group = getattr(settings, section), getattr(from_file, section)
        for field in dataclasses.fields(group):
            value = getattr(group, field.name)
            source = _source(section, field.name, value, getattr(file_group, field.name), raw, settings.problems)
            rows.append((f"{section}.{field.name}", json.dumps(_plain(value)), source))
    width = max(len(name) for name, _, _ in rows)
    lines += [f"{name:<{width}} = {value}  ({source})" for name, value, source in rows]
    if settings.problems:
        lines += ["", "Problems in the settings:"]
        lines += [f"  - {problem}" for problem in settings.problems]
    return lines


def main(action: str) -> int:
    if action == "path":
        print(app_settings.settings_path())
        return 0
    print("\n".join(show_lines()))
    return 0
