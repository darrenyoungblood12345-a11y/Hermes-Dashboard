"""The Cost card's fragment."""
import logging

from fastapi import APIRouter, Request

from app.deps import templates
from app.errors import section_error_message
from app.services import agent_sync
from app.services.cost import get_cost_summary, get_plan_cards

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/partials")

PERIODS = ["day", "week", "month", "year", "all"]


@router.get("/cost")
def cost(request: Request, period: str = "day"):
    if period not in PERIODS:
        period = "day"
    context = {"period": period, "periods": PERIODS}
    try:
        # Rendered in here too: a figure the card can't format (a provider's
        # missing cost, say) raised from the render, past this handler, so the
        # shared error card replaced the card anyway.
        # A mirror agent's copy that is due is pulled on a thread: the card
        # shows the copy it has, and the next poll the new one.
        agent_sync.ensure_all_fresh()
        # First, and kept for the error branch: the Claude Cloud, Claude Pro
        # and Codex cards read dashboard.db, and show without Hermes's state.db.
        # The summary comes right after them, to count the reading their
        # provider cards were made from (get_plan_cards).
        context["plans"] = get_plan_cards(period)
        return templates.TemplateResponse(request, "partials/cost.html", {
            **context, "summary": get_cost_summary(period),
        })
    except Exception as exc:
        # The card keeps its period buttons and its 45 s poll around the error,
        # so it comes back by itself once state.db can be read again. The shared
        # error card replaced both, and the card stayed broken until a reload.
        logger.exception("Cost card: couldn't load usage for period=%s", period)
        context["error"] = section_error_message(exc)
    if "plans" in context:
        try:
            return templates.TemplateResponse(request, "partials/cost.html", context)
        except Exception:
            # A plan card the template can't render: the error alone.
            logger.exception("Cost card: couldn't render the plan cards for period=%s", period)
            del context["plans"]
    return templates.TemplateResponse(request, "partials/cost.html", context)
