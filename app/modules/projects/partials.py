"""The Projects list's and a project's fragments (Home and the Hermes page)."""
from fastapi import APIRouter, Request

from app.deps import templates
from app.services.projects import ProjectUnreadable, get_project_detail, list_projects

router = APIRouter(prefix="/partials")


@router.get("/projects")
def projects(request: Request, scope: str = "condensed", new_project: str = ""):
    return templates.TemplateResponse(request, "partials/projects.html", {
        "projects": list_projects(),
        "scope": scope,
        # The New Project modal (full list only) loads open at its goal.
        "plan_project": scope == "full" and new_project == "plan",
    })


@router.get("/projects/{slug}")
def project_detail(request: Request, slug: str, scope: str = "condensed"):
    # The modal opens from Home (#sec-projects) or Hermes (#sec-projects-full);
    # its delete button must re-render whichever list is actually on the page.
    try:
        project, unreadable = get_project_detail(slug), None
    except ProjectUnreadable as e:
        project, unreadable = None, str(e)
    response = templates.TemplateResponse(request, "partials/project_detail.html", {
        "project": project,
        "unreadable": unreadable,
        "scope": "full" if scope == "full" else "condensed",
    })
    if project is None:
        # A row for a project deleted elsewhere, or whose file can't be read
        # any more: the list drops it, or shows the file read-only.
        response.headers["HX-Trigger"] = "projects-changed"
    return response
