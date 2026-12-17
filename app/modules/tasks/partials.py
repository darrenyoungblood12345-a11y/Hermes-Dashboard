"""The Tasks card's fragment."""
from fastapi import APIRouter, Request

from app import agents
from app.deps import templates
from app.services import agent_sync
from app.services.tasks import mirror_tasks_card_context, tasks_card_context

router = APIRouter(prefix="/partials")


@router.get("/tasks")
def tasks(request: Request, agent: str = ""):
    # Home's card lists every agent's jobs (tasks_card_context). ?agent=
    # names a mirror agent whose own page shows only its jobs, to look at.
    viewed = agents.get_agent(agent)
    agent_sync.ensure_all_fresh()
    if viewed.is_mirror:
        return templates.TemplateResponse(request, "partials/tasks.html", mirror_tasks_card_context(viewed))
    return templates.TemplateResponse(request, "partials/tasks.html", tasks_card_context())
