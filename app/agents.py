"""The Hermes agents the dashboard shows.

The local agent, whose home the dashboard reads off this machine's disk, and
any read-only mirrors of agents on other machines, listed in agents.json in
the dashboard's data folder (deploy/MIRROR_AGENTS.md). Without that file there
is one agent, and every page is as it was before mirrors existed.
"""
import json
import logging
import re
from dataclasses import replace
from pathlib import Path

from app.agent_context import LOCAL_AGENT, Agent
from app.config import DASHBOARD_DATA_DIR
from app.settings import RESERVED_AGENT_IDS

logger = logging.getLogger(__name__)

AGENTS_FILE = DASHBOARD_DATA_DIR / "agents.json"
# Each mirror's copy of its agent's home, and the state of its sync.
AGENTS_DIR = DASHBOARD_DATA_DIR / "agents"
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,23}")
LABEL_CHARS = 24
# A row tag sits in a narrow column beside each row (app.css .agent-tag).
TAG_CHARS = 4
# "place": where the agent runs, as a sentence names it ("the studio Mac").
PLACE_CHARS = 32

# (file, mtime_ns, size) the agents were last read at, and what was read.
_loaded: dict = {"key": None, "agents": (LOCAL_AGENT, ())}


class UnknownAgent(RuntimeError):
    """A request named an agent agents.json doesn't list."""


def _text(value, limit: int) -> str:
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else ""


def _host(entry) -> tuple[str, tuple[str, ...]] | None:
    """An ssh host and the options that go with it, None for one that could
    be read as an option or a command (a leading "-", whitespace)."""
    if isinstance(entry, str):
        entry = {"host": entry}
    if not isinstance(entry, dict):
        return None
    host, options = entry.get("host"), entry.get("options") or []
    if not isinstance(host, str) or not host or host.startswith("-") or any(c.isspace() for c in host):
        return None
    if not isinstance(options, list) or not all(isinstance(option, str) for option in options):
        return None
    return host, tuple(options)


def _mirror(entry, taken: set[str]) -> Agent | None:
    if not isinstance(entry, dict):
        return None
    agent_id = entry.get("id")
    label, tag = _text(entry.get("label"), LABEL_CHARS), _text(entry.get("tag"), TAG_CHARS)
    if not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id) or agent_id in taken:
        return None
    if agent_id in RESERVED_AGENT_IDS:
        return None
    if not label or not tag:
        return None
    hosts = entry.get("hosts") or []
    parsed = [_host(host) for host in hosts] if isinstance(hosts, list) else [None]
    source_dir = entry.get("source_dir")
    if None in parsed or (not parsed and not isinstance(source_dir, str)):
        return None
    # The first word of the command ssh runs: never one that starts like an
    # option (agent_sync.ssh_command also ends ssh's own options with "--").
    remote_python = _text(entry.get("remote_python"), 1024) or "/usr/bin/python3"
    if remote_python.startswith("-"):
        return None
    return Agent(
        id=agent_id, label=label, tag=tag,
        home=AGENTS_DIR / agent_id / "home",
        hosts=tuple(parsed),
        remote_home=_text(entry.get("remote_home"), 1024) or "~/.hermes",
        remote_hermes=_text(entry.get("remote_hermes"), 1024),
        remote_python=remote_python,
        source_dir=Path(source_dir) if isinstance(source_dir, str) and source_dir else None,
        web_ui_url=_text(entry.get("web_ui_url"), 2048),
        where=_text(entry.get("place"), PLACE_CHARS),
    )


def _why_taken(agent_id: str, local_id: str) -> str:
    if agent_id == local_id:
        return "that is the local agent's id"
    if agent_id in RESERVED_AGENT_IDS:
        return ("that is one of the Board's own ids. Give it another; to keep its copy, rename "
                f"{AGENTS_DIR / agent_id} to the new id first, then change the id in the file")
    return "an earlier mirror has that id"


def _read(path: Path) -> tuple[Agent, tuple[Agent, ...]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return LOCAL_AGENT, ()
    except (OSError, ValueError) as error:
        logger.warning("Couldn't read %s (%s): showing the local agent only", path, error)
        return LOCAL_AGENT, ()
    if not isinstance(data, dict):
        logger.warning("%s isn't an object: showing the local agent only", path)
        return LOCAL_AGENT, ()
    named = data.get("local") if isinstance(data.get("local"), dict) else {}
    local = replace(
        LOCAL_AGENT,
        label=_text(named.get("label"), LABEL_CHARS) or LOCAL_AGENT.label,
        tag=_text(named.get("tag"), TAG_CHARS) or LOCAL_AGENT.tag,
    )
    mirrors, taken = [], {local.id, *RESERVED_AGENT_IDS}
    entries = data.get("mirrors") if isinstance(data.get("mirrors"), list) else []
    for entry in entries:
        agent_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(agent_id, str) and agent_id in taken:
            logger.warning("%s: skipping the mirror %r: %s", path, agent_id, _why_taken(agent_id, local.id))
            continue
        mirror = _mirror(entry, taken)
        if mirror is None:
            logger.warning("%s: skipping a mirror that isn't valid: %r", path, entry)
            continue
        taken.add(mirror.id)
        mirrors.append(mirror)
    return local, tuple(mirrors)


def _agents() -> tuple[Agent, tuple[Agent, ...]]:
    """(local, mirrors), read again whenever agents.json changes."""
    try:
        stat = AGENTS_FILE.stat()
        key = (str(AGENTS_FILE), stat.st_mtime_ns, stat.st_size, str(AGENTS_DIR))
    except OSError:
        key = (str(AGENTS_FILE), None, None, str(AGENTS_DIR))
    if _loaded["key"] != key:
        _loaded["agents"], _loaded["key"] = _read(AGENTS_FILE), key
    return _loaded["agents"]


def local_agent() -> Agent:
    return _agents()[0]


def mirror_agents() -> tuple[Agent, ...]:
    return _agents()[1]


def all_agents() -> tuple[Agent, ...]:
    local, mirrors = _agents()
    return (local, *mirrors)


def multi_agent() -> bool:
    return bool(mirror_agents())


def get_agent(agent_id: str = "") -> Agent:
    """The agent a request names: the local one for "" or its own id. An id
    nothing lists raises, so a page never shows the local agent's data under
    another agent's name."""
    local, mirrors = _agents()
    if not agent_id or agent_id == local.id:
        return local
    for mirror in mirrors:
        if mirror.id == agent_id:
            return mirror
    raise UnknownAgent(f"No Hermes agent is set up as {agent_id!r}")
