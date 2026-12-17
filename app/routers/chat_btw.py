"""What web chat's Hermes side commands fetch later (hermes_side_commands.py):
a /btw answer, polled until Hermes has given it, and a /export archive."""
import re

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response

from app.deps import templates
from app.markdown import render_chat_markdown, render_markdown
from app.services import hermes_side_commands

router = APIRouter()

_BTW_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")
_GONE = ("This side question's answer is no longer here: answers are kept for "
         f"{hermes_side_commands.BTW_KEEP_S // 60} minutes, and not across a dashboard restart. Ask again with "
         "`/btw`.")


@router.get("/chat/btw/{btw_id}")
async def chat_btw(request: Request, btw_id: str):
    """A /btw side question: the same poll again while Hermes is answering
    (chat_command_view.html's command-poll, swapped outerHTML), else its
    answer, marked as not kept in the chat, or why there is none."""
    entry = hermes_side_commands.side_question(btw_id) if _BTW_ID_RE.fullmatch(btw_id) else None
    context = {"poll_url": "", "answer_html": "", "error_html": ""}
    if entry is None:
        context["error_html"] = render_markdown(_GONE)
    elif entry.ended is None:
        context["poll_url"] = f"/chat/btw/{entry.id}"
    else:
        answer, error = hermes_side_commands.side_answer(entry)
        # Hermes's answer is the model's words (its line breaks kept); why
        # there is none is the dashboard's. Both sanitized.
        context["answer_html"] = render_chat_markdown(answer) if answer else ""
        context["error_html"] = render_markdown(error) if error else ""
    return templates.TemplateResponse(request, "partials/chat_btw.html", context)


@router.api_route("/chat/hermes-export/{token}", methods=["GET", "HEAD"])
async def chat_hermes_export(token: str):
    """/export's download: the profile archive `hermes profile export` made,
    while its link is kept (hermes_side_commands.EXPORT_KEEP_S)."""
    found = hermes_side_commands.export_file(token)
    if found is None:
        return Response("This export link has expired: run /export profile again.", status_code=404,
                        media_type="text/plain")
    path, name = found
    return FileResponse(path, media_type="application/gzip", filename=name, headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
