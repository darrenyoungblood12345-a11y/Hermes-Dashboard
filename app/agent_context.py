"""Which Hermes agent a request is reading.

The dashboard sits beside one Hermes agent (the local one) and reads its home
straight off disk. A second agent on another machine is shown from a read-only
copy of its home (a mirror, kept by app/services/agent_sync.py). A route that
shows a mirror wraps its work in agent_scope(); everything it calls then
resolves its paths through path_for() and its caches through cache_scope().

Standard library and app.settings only (which imports nothing of app):
app.cache and app.config import this module.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from app import settings


@dataclass(frozen=True)
class Agent:
    id: str
    label: str
    tag: str
    # The mirror's copy of the agent's Hermes home. None: the local agent,
    # whose paths are the modules' own constants.
    home: Path | None = None
    # How the mirror is pulled: ssh hosts tried in order (a host, or a
    # {"host", "options"} pair), or a local folder for tests and the fixture.
    hosts: tuple = ()
    remote_home: str = ""
    remote_hermes: str = ""
    remote_python: str = "/usr/bin/python3"
    source_dir: Path | None = None
    web_ui_url: str = ""
    # Where the agent runs, as the pages say it ("this agent runs on the
    # laptop"): "" reads as "the <label>".
    where: str = ""

    @property
    def place(self) -> str:
        return self.where or f"the {self.label}"

    @property
    def is_mirror(self) -> bool:
        return self.home is not None


def _local_agent() -> Agent:
    """The agent beside the dashboard, as dashboard.yaml's `agent` names it."""
    named = settings.current().agent
    return Agent(id=named.id, label=named.label, tag=named.tag, where=named.where)


LOCAL_AGENT = _local_agent()

_active: ContextVar[Agent | None] = ContextVar("active_agent", default=None)


def current_agent() -> Agent:
    return _active.get() or LOCAL_AGENT


@contextmanager
def agent_scope(agent: Agent):
    """Read *agent* until the block ends. Build the whole response inside the
    block: a generator or a template rendered after it reads the local agent."""
    token = _active.set(agent)
    try:
        yield agent
    finally:
        _active.reset(token)


def path_for(local: Path, *relative: str) -> Path:
    """*local* itself for the local agent, so a module constant (and a test's
    patch of it) is what gets read; the same file in the mirror otherwise."""
    agent = _active.get()
    if agent is None or agent.home is None:
        return local
    return agent.home.joinpath(*relative)


def cache_scope() -> str:
    """The part of a cache key that keeps one agent's results from another's."""
    agent = _active.get()
    return agent.id if agent is not None and agent.home is not None else ""


def require_local(what: str) -> None:
    """Refuse an action on a mirror: it would run on the local agent, under
    the other agent's name."""
    agent = _active.get()
    if agent is not None and agent.home is not None:
        raise RuntimeError(f"{what} is not available for {agent.label}: it is shown read-only")
