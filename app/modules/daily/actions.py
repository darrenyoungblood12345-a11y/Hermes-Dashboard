"""Daily Overview's suggestions: "Do it" hands one to Hermes."""
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.deps import templates

router = APIRouter(prefix="/actions")


@router.post("/daily/dispatch")
def daily_dispatch(
    request: Request,
    date: str = Form(...),
    index: int = Form(...),
    fingerprint: str = Form(""),
):
    from app.services.daily_actions import (
        dispatch,
        get_suggestion,
        is_handoff_running,
        is_suggestion_done,
        suggestion_fingerprint,
    )

    suggestion = get_suggestion(date, index)
    status = None  # gone (or an example row): "suggestion not found"
    # Rewritten since the page showed it: the one there now is not the one
    # whose text was clicked. A page from before this check sends no
    # fingerprint, so it can't say which one it shows either.
    changed = suggestion is not None and suggestion_fingerprint(suggestion) != fingerprint
    if suggestion is not None and not changed:
        done = is_suggestion_done(date, index, suggestion)
        # Its earlier hand-off's chat turn is still running: no second run.
        in_progress = not done and is_handoff_running(date, index, suggestion)
        if not (done or in_progress):
            # Not marked done here: /chat/send does that once the handed-off
            # turn completes, so a hand-off that fails or never gets sent can
            # be redone.
            href = dispatch(date, index, suggestion)["href"]
            if request.headers.get("HX-Request"):
                return Response(status_code=204, headers={"HX-Redirect": href})
            return RedirectResponse(href, status_code=303)
        status = {**suggestion, "fingerprint": fingerprint, "done": done, "in_progress": in_progress}
    # The status the card would render replaces the one clicked (outerHTML),
    # so a hand-off already running polls until it ends, as on a reload.
    return templates.TemplateResponse(request, "partials/daily_suggestion_status.html", {
        "date": date,
        "index": index,
        "s": status,
        "changed": changed,
        "is_example": False,
    })
