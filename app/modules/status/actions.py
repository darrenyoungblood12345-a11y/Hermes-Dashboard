"""The Model card's switch and the Version card's update check."""
from fastapi import APIRouter, Form, Request

from app.deps import templates
from app.routers._shared import _form_error
from app.services.model import get_model_info, set_model

router = APIRouter(prefix="/actions")


def _render_model(request: Request, error: str | None = None, saved: bool = False,
                  focus_add_model: bool = False):
    return templates.TemplateResponse(request, "partials/model.html", {
        "info": get_model_info(),
        "action_error": error,
        "saved": saved,
        "focus_add_model": focus_add_model,
    })


@router.post("/model/switch")
def model_switch(request: Request, model: str = Form(...), view: str = Form("select")):
    # view: "select" (the card's select) or "dialog" (the "+ Add Model" form).
    from_dialog = view == "dialog"
    try:
        set_model(model)
    except (ValueError, RuntimeError) as e:
        if from_dialog:
            # The modal stays open with the typed id, and says why.
            return _form_error(request, str(e)[:200])
        return _render_model(request, error=str(e)[:200])
    # After "+ Add Model", focus goes back to its button.
    return _render_model(request, saved=True, focus_add_model=from_dialog)


@router.post("/update/check")
def update_check(request: Request):
    from app.services.version import check_for_updates, get_version_info

    try:
        info = check_for_updates()
        error = None
    except Exception as e:
        info = get_version_info()
        error = f"update check failed: {str(e)[:200]}"
    return templates.TemplateResponse(request, "partials/version.html", {
        "info": info,
        "action_error": error,
    })
