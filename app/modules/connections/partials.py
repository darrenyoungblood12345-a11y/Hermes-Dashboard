"""The Connections card's fragment."""
from fastapi import APIRouter, Request

from app.deps import templates
from app.services.connections import get_connections_summary

router = APIRouter(prefix="/partials")


@router.get("/connections")
def connections(request: Request):
    from app.services import platforms as platforms_service

    return templates.TemplateResponse(request, "partials/connections.html", {
        "summary": get_connections_summary(),
        **platforms_service.connections_card_state(),
    })
