"""Daily Overview's fragment."""
from fastapi import APIRouter, Request

from app.deps import templates
from app.services.daily import get_daily_overview

router = APIRouter(prefix="/partials")


@router.get("/daily-overview")
def daily_overview(request: Request, limit: int = 31):
    return templates.TemplateResponse(request, "partials/daily_overview.html", {
        "entries": get_daily_overview(limit),
    })
