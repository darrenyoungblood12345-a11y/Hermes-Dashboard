"""The Skills card's fragments: the list, its search results, a skill."""
from fastapi import APIRouter, Request

from app.agent_views import agent_context, page_agents, viewing
from app.deps import templates
from app.services.skills import get_skill_detail, list_skills

router = APIRouter(prefix="/partials")


@router.get("/skills")
def skills(request: Request, mode: str = "condensed", q: str = "", part: str = "", agent: str = ""):
    # The search box asks for part=results: just the grid plus the count
    # out of band, so the box the user is typing in is never re-rendered.
    # agent: whose skills ("" for the local agent's), as for the cards of
    # the Hermes page (partials_hermes).
    mode = "full" if mode == "full" else "condensed"
    results_only = part == "results"
    template = "partials/skills_results.html" if results_only else "partials/skills.html"
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, template, {
            "skills": list_skills(q),
            "mode": mode,
            "q": q,
            "count_oob": results_only,
            # Home's card (condensed) can show either agent's skills; the
            # Hermes pages' full one shows its page's agent.
            "switch_agents": page_agents() if mode == "condensed" else [],
            **agent_context(viewed),
        })


@router.get("/skills/{skill_path:path}")
def skill_detail(request: Request, skill_path: str, mode: str = "condensed", agent: str = ""):
    # Opened from a card of Home's (condensed) or Hermes' (full) Skills list:
    # the modal returns focus to that card by id when it closes.
    with viewing(agent) as viewed:
        return templates.TemplateResponse(request, "partials/skill_detail.html", {
            "detail": get_skill_detail(skill_path),
            "path": skill_path,
            "mode": "full" if mode == "full" else "condensed",
            **agent_context(viewed),
        })
