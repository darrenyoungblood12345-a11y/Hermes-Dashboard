"""A mirror agent's Sync now."""
from fastapi import APIRouter, Request

from app import agents

router = APIRouter(prefix="/actions")


@router.post("/agents/{agent_id}/sync")
def agent_sync_now(request: Request, agent_id: str):
    """Sync now: pull a mirror agent's copy again, everything, changed or
    not. The pull runs on a thread; the card answers at once, as "syncing",
    and polls until it has ended."""
    from app.modules.agents.partials import render_agent_sync
    from app.services import agent_sync

    agent = agents.get_agent(agent_id)
    if agent.is_mirror:
        agent_sync.request_sync(agent, force=True)
    return render_agent_sync(request, agent_id)
