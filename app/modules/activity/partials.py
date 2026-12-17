"""The Activity card's fragment."""
from fastapi import APIRouter, Request

from app.deps import templates
from app.services import agent_sync
from app.services.activity import get_activity

router = APIRouter(prefix="/partials")


@router.get("/activity")
def activity(request: Request, cursor: str = "", types: str = ""):
    type_list = [t for t in types.split(",") if t] or None
    agent_sync.ensure_all_fresh()
    result = get_activity(cursor=cursor or None, types=type_list)
    return templates.TemplateResponse(request, "partials/activity.html", {
        "items": result["items"],
        "next_cursor": result["next_cursor"],
        "sessions_error": result.get("sessions_error"),
        "types": types,
        "append": bool(cursor),
    })
