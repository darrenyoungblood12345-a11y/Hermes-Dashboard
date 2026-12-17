"""The Stack, Version, Model and Stats cards' fragments."""
from fastapi import APIRouter, Request

from app.agent_views import agent_context, page_agents, viewing
from app.deps import templates
from app.services.model import get_model_info
from app.services.sessions_stats import get_stats
from app.services.stack import get_stack
from app.services.version import get_version_info

router = APIRouter(prefix="/partials")


@router.get("/stack")
def stack(request: Request, agent: str = ""):
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, "partials/stack.html", {
            "stack": get_stack(), "switch_agents": page_agents(), **agent_context(viewed),
        })


# agent: the Hermes agent the card shows ("" for the local one). The card is
# rendered inside viewing(), which reads a mirror from its copy.
@router.get("/version")
def version(request: Request, agent: str = ""):
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, "partials/version.html", {
            "info": get_version_info(), **agent_context(viewed),
        })


@router.get("/model")
def model(request: Request, agent: str = ""):
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, "partials/model.html", {
            "info": get_model_info(), **agent_context(viewed),
        })


@router.get("/stats")
def stats(request: Request, agent: str = ""):
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, "partials/stats.html", {
            "stats": get_stats(), **agent_context(viewed),
        })
