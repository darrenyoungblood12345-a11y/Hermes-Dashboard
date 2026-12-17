"""The Memory card's fragment."""
from fastapi import APIRouter, Request

from app.agent_views import agent_context, page_agents, viewing
from app.deps import templates
from app.services.memory import get_full_content, get_memory_summary, get_recent_entries

router = APIRouter(prefix="/partials")


@router.get("/memory")
def memory(request: Request, scope: str = "condensed", store: str = "memory", agent: str = ""):
    # The template branches on "condensed" and the view on "full"; anything
    # else used to reach the full branch without its data and 500.
    scope = "full" if scope == "full" else "condensed"
    with viewing(agent) as viewed:
        context = {
            "scope": scope,
            "summary": get_memory_summary(),
            # Home's card can show either agent's memory; the gauge of a
            # Hermes page (the same partial, in #sec-memory-gauge) its own.
            "switch_agents": page_agents() if request.headers.get("HX-Target") == "sec-memory" else [],
            **agent_context(viewed),
        }
        if scope == "full":
            context["full"] = get_full_content(store)
        else:
            context["recent"] = get_recent_entries()
        return templates.TemplateResponse(request, "partials/memory.html", context)
