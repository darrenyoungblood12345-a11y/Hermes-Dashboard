"""What a route needs to show one Hermes agent or the other.

A route that takes `?agent=<id>` wraps its work in viewing(): the local agent
is read as always, a mirror (app/agents.py) from its copy, which is pulled
again on a thread when it is due. The response is built inside the block:
a template rendered after it would read the local agent.
"""
from contextlib import contextmanager
from collections.abc import Iterator

from app import agents
from app.agent_context import Agent, agent_scope
from app.services import agent_sync


@contextmanager
def viewing(agent_id: str = "") -> Iterator[Agent]:
    """Read the agent a request names until the block ends. An id nothing
    lists raises (agents.UnknownAgent): the section shows its error card,
    never the local agent's data under another name."""
    agent = agents.get_agent(agent_id)
    if not agent.is_mirror:
        yield agent
        return
    agent_sync.ensure_fresh(agent)
    with agent_scope(agent):
        yield agent


def describe(agent: Agent) -> dict:
    """An agent as the templates use it."""
    return {
        "id": agent.id, "label": agent.label, "tag": agent.tag, "place": agent.place,
        "is_local": not agent.is_mirror,
        # A mirror is looked at, never acted on: its cards drop their controls.
        "read_only": agent.is_mirror,
        "web_ui_url": agent.web_ui_url,
        "sync": agent_sync.sync_status(agent) if agent.is_mirror else None,
    }


def agent_context(agent: Agent) -> dict:
    """The template context every agent-aware partial shares."""
    return {"agent": describe(agent), "read_only": agent.is_mirror}


def page_agents() -> list[dict]:
    """The agents to choose between on a page: none with only one."""
    return [describe(agent) for agent in agents.all_agents()] if agents.multi_agent() else []
