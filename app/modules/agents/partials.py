"""A mirror agent's sync card."""
from fastapi import APIRouter, Request

from app import agents
from app.agent_views import describe
from app.deps import templates
from app.services import agent_sync

router = APIRouter(prefix="/partials")


def render_agent_sync(request: Request, agent_id: str, seen: str = ""):
    """A mirror agent's sync card. *seen* is the end of the last pull the
    page knows of: once a newer one has ended, the answer tells the page's
    other cards to load the new copy (HX-Trigger: agent-synced)."""
    viewed = agents.get_agent(agent_id)
    if not viewed.is_mirror:
        raise agents.UnknownAgent(f"{viewed.label} is this machine's own agent: it has no copy to sync")
    agent_sync.ensure_fresh(viewed)
    described = describe(viewed)
    response = templates.TemplateResponse(request, "partials/agent_sync.html", {"agent": described})
    finished = str(described["sync"]["finished_at"] or "")
    if seen and finished and seen != finished:
        response.headers["HX-Trigger"] = "agent-synced"
    return response


@router.get("/agents/{agent_id}/sync")
def agent_sync_card(request: Request, agent_id: str, seen: str = ""):
    return render_agent_sync(request, agent_id, seen)
