"""The Projects actions: create, plan with Hermes, save a plan from chat,
delete, and edit a project's tasks and widgets. Each answers with the
refreshed list, card or modal, so the HTMX swap shows the new state."""
from fastapi import APIRouter, Form, Request

from app.deps import templates
from app.routers._shared import _form_error
from app.services.projects import PROJECT_FLOW_PROMPT

router = APIRouter(prefix="/actions")


def _render_projects(request: Request, scope: str = "full", error: str | None = None,
                     saved: str | None = None, created: str | None = None,
                     focus_project: str | None = None, focus_list: bool = False):
    from app.services.projects import list_projects

    return templates.TemplateResponse(request, "partials/projects.html", {
        "projects": list_projects(),
        "scope": scope,
        "action_error": error,
        "saved": saved,
        "created": created,
        "focus_project": focus_project,
        "focus_list": focus_list,
    })


def _listed_after(items: list[str], item: str) -> str | None:
    """The item listed after `item`, or None when it is the last or not there.

    A deleted project card or row, or a removed widget, takes the button that
    had focus with it: focus moves to what now sits in its place (htmx focuses
    the [autofocus] element once the swap settles)."""
    if item not in items:
        return None
    index = items.index(item) + 1
    return items[index] if index < len(items) else None


@router.post("/projects/create")
def project_create(
    request: Request,
    name: str = Form(...),
    description: str = Form(""),
    view: str = Form("modal"),
):
    from app.routers.partials_projects import render_project_created
    from app.services.projects import create_project

    try:
        slug = create_project(name, description)
    except ValueError as e:
        return _form_error(request, str(e))
    # /projects: the new card, where its name sorts, with focus, and
    # "Created “<name>”"; the other cards stay as they are.
    if view == "page":
        return render_project_created(request, slug, name.strip())
    # Projects (Full) on Hermes says what it made, like Save plan from chat:
    # the list is sorted, so the new row can be anywhere. Focus goes to that
    # row, which brings it into view (partials/projects.html).
    return _render_projects(request, created=name.strip(), focus_project=slug)


@router.post("/projects/start-flow")
async def project_start_flow(request: Request, goal: str = Form(...)):
    from app.services.chat import start_chat_job

    goal = goal.strip()
    if not goal:
        # `required` lets whitespace through, and a blank goal would start a
        # (paid) planning run about nothing. The New Project modal stays open
        # with the error in the form's own .form-error (partials/projects.html).
        return _form_error(request, "Describe your goal for Hermes to plan.")
    visible_text = f"[Project planning] {goal}"
    # Hermes gets the planning prompt; the jobs view and a retry show the goal.
    job_id = start_chat_job(PROJECT_FLOW_PROMPT.format(goal=goal), None, visible_text=visible_text)
    # The plan runs in a new Hermes session, so the chat becomes a new chat
    # owned by this run: follow-ups and "Save plan from chat" must not reach
    # the session that was open before.
    return templates.TemplateResponse(request, "partials/chat_send.html", {
        "text": visible_text,
        "job_id": job_id,
        "reset_session": True,
    })


@router.post("/projects/save-from-chat")
def project_save_from_chat(request: Request, session_id: str = Form("")):
    from app.db import StateDbUnavailable
    from app.services.projects import get_project_detail, save_project_from_markdown
    from app.services.sessions import latest_replies

    session_id = session_id.strip()
    if not session_id:
        return _render_projects(request, error="No active chat session — start a planning chat first.")
    try:
        # The replies the chat shows, newest first: a plan Hermes compacted
        # away from its context, or one in an earlier compression segment,
        # is still in the chat (and a reply /undo removed is not).
        replies = latest_replies(session_id, 10)
    except StateDbUnavailable as e:
        return _render_projects(request, error=str(e))
    if not replies:
        return _render_projects(request, error="No assistant reply found in the current session yet.")
    plans = [reply for reply in replies if "```project" in reply]
    if not plans:
        return _render_projects(request, error="No project plan block found in recent assistant replies.")
    try:
        slug = save_project_from_markdown(plans[0])
    except ValueError as e:
        return _render_projects(request, error=f"Couldn't save the plan: {e}")
    # Say which project it saved: the list is sorted, so its new row can be
    # anywhere. Focus stays on the button (partials/projects.html).
    detail = get_project_detail(slug)
    return _render_projects(request, saved=detail["name"] if detail else slug)


@router.post("/projects/{slug}/delete")
def project_delete(
    request: Request, slug: str, view: str = Form("modal"), scope: str = Form("full"),
    expect: str = Form(""), shown_at: float = Form(0.0),
):
    from app.routers.partials_projects import render_project_removed
    from app.services.projects import delete_project, last_deleted_at, list_projects

    # Home/Hermes: focus goes to the next project's row, or after the last one
    # to the list. list_projects sorts by file name, so this finds it also when
    # the project was already deleted elsewhere (which delete_project counts
    # as deleted, no error). A file listed read-only has no row to focus.
    # /projects takes out only this card; focus goes to the card now in its
    # place (static/js/project-card.js).
    following = next(
        (p["slug"] for p in list_projects() if not p.get("unreadable") and f"{p['slug']}.md" > f"{slug}.md"),
        None,
    )
    # `expect` is the name of the project the user confirmed the delete for
    # (the card's and the modal's Delete send it) and `shown_at` when it was
    # shown: one changed, or deleted and made again, since isn't deleted. A
    # page from before they were sent can't say which project it showed, and
    # deletes nothing that could be another one: see delete_project.
    try:
        delete_project(slug, expected=expect, shown_at=shown_at)
        error = None
    except ValueError as e:
        error = str(e)
    if view == "page":
        return render_project_removed(request, slug, error=error)
    if error is not None:
        # Refused, the modal stays open, showing the project as it is now and
        # why, with focus. The list re-rendered in its place closed it, said
        # why at the top of the list, out of sight on a phone, and focused the
        # next row as if the project were gone. The list behind it refreshes.
        response = _render_project_tasks_view(request, slug, view, scope, error, focus_error=True)
        response.headers["HX-Retarget"] = "closest .modal-backdrop"
        response.headers["HX-Reswap"] = "outerHTML"
        response.headers["HX-Trigger"] = "projects-changed"
        # A chat about the project on the same page keeps it when it only
        # changed, and lets go of it when it is another one by now: made under
        # its slug after a delete that is newer than the chat's page (chat.js).
        response.headers["X-Project-Deleted-At"] = str(last_deleted_at(slug))
        return response
    return _render_projects(request, scope="full" if scope == "full" else "condensed",
                            focus_project=following, focus_list=following is None)


@router.post("/projects/{slug}/task")
def project_task_toggle(
    request: Request,
    slug: str,
    section: str = Form(...),
    index: int = Form(...),
    done: str = Form("false"),
    expect: str | None = Form(None),
    twins: int | None = Form(None),
    view: str = Form("modal"),
    scope: str = Form("full"),
):
    from app.services.projects import get_project_detail, toggle_task

    # `done` is the box's own value, sent only while it is checked, so it is
    # the state the user left it in when the (maybe queued) request went out.
    # `expect` is the task text the box showed (as for rename and remove), so a
    # stale index can't tick whichever task moved into its place, and `twins`
    # how many tasks had that text, so it can't tick a twin that did.
    try:
        toggle_task(slug, section, index, done == "true", expected=expect, twins=twins)
        error = None
    except ValueError as e:
        error = str(e)
    if error is None:
        # The box already shows what was saved, so nothing replaces it (a
        # replaced box lost a second click queued behind the first); only the
        # card's progress and error change, out of band. The list behind a
        # Home/Hermes modal re-fetches its rows on this event
        # (partials/projects.html).
        return templates.TemplateResponse(request, "partials/project_task_toggled.html", {
            "project": get_project_detail(slug),
            "view": view,
            "scope": "full" if scope == "full" else "condensed",
        }, headers={"HX-Trigger": "projects-changed"})
    # The page was stale (project deleted, tasks edited elsewhere, so the index
    # is out of range or holds another task): re-render the whole card or modal
    # from the server, with the error, in place of the row. Focus stays on this
    # task's box, wherever the task is now. (A /projects card whose project is
    # gone is taken out instead, which sets its own target.)
    response = _render_project_tasks_view(request, slug, view, scope, error,
                                          focus_task=(section, index, "done"), expect=expect)
    response.headers.setdefault(
        "HX-Retarget", "closest .project-card" if view == "inline" else "closest .modal-backdrop"
    )
    response.headers.setdefault("HX-Reswap", "outerHTML")
    return response


def _render_project_tasks_view(
    request: Request, slug: str, view: str, scope: str, error: str | None,
    focus_add: str | None = None, focus_task: tuple[str, int, str] | None = None,
    expect: str | None = None, text: str | None = None, focus_error: bool = False,
):
    """The whole expanded card (view=inline, /projects) or project modal
    (Home/Hermes) after a task edit, with any error shown inside it.

    A successful edit moved the project's tasks or progress, and a project
    deleted elsewhere still has its row, so in both cases the list behind a
    modal re-fetches its rows (projects-changed, partials/projects.html).

    The control the edit came from (a task's ✕, its rename field, Add) has no
    id, so htmx can't put focus back by id: the re-rendered control marked
    [autofocus] takes it once the swap settles. `focus_add` is the section
    whose add-task input gets it (after Enter there, htmx keeps focus in it
    at once, by its id: static/js/project-card.js). `focus_task` is
    (section, index, control): the task's checkbox ("done"), ✎ ("rename") or
    ✕ ("remove"); past the section's last task, its add input, which is
    where Tab went next.

    A refused edit (`error`) names its task by `expect`, the text the user saw:
    the list may have changed elsewhere, so the row at `index` (which htmx
    would refocus by its box's id) can be another task, and Space to "try
    again" ticked that one. Focus goes to the task with that text, the one
    nearest `index` if several have it, or to the error if it's gone.

    A refused add or rename gives back the `text` it sent, in the field it
    was typed in (the add input; the task's rename field, left open), so it
    can be fixed and sent again: the card used to come back with the add
    input empty, or the rename closed on the old name. What was typed after
    Enter goes after it (static/js/project-card.js).

    `focus_error` puts focus on the error itself (a refused Delete project).

    A project deleted elsewhere: the modal says so in a dialog of its own
    (project_detail.html); a /projects card is taken out, and the page says
    so (render_project_gone).
    """
    from app.routers.partials_projects import render_project_gone, render_project_unreadable
    from app.services.projects import ProjectUnreadable, get_project_detail

    # A project whose file can't be read (any more) refuses every edit: the
    # card or modal is replaced by one that says what is wrong with the file.
    unreadable = None
    try:
        project = get_project_detail(slug)
    except ProjectUnreadable as e:
        if view == "inline":
            return render_project_unreadable(request, slug, e)
        project, unreadable = None, str(e)
    if project is None and view == "inline":
        return render_project_gone(request)
    if focus_task is not None and project is not None:
        section, index, control = focus_task
        tasks = {"hermes": project["hermes_tasks"], "user": project["user_tasks"]}.get(section, [])
        if error is not None and expect is not None:
            same = [i for i, task in enumerate(tasks) if task["text"] == expect.strip()]
            if same:
                focus_task = (section, min(same, key=lambda i: abs(i - index)), control)
            else:
                focus_task, focus_error = None, True
        elif not 0 <= index < len(tasks):
            focus_task, focus_add = None, section
    context = {
        "project": project,
        "action_error": error,
        "focus_add": focus_add,
        "focus_task": focus_task,
        "focus_error": focus_error,
        "refused_text": text if error is not None else None,
    }
    if view == "inline":
        response = templates.TemplateResponse(
            request, "partials/project_card_inline.html", {**context, "expanded": True}
        )
    else:
        response = templates.TemplateResponse(request, "partials/project_detail.html", {
            **context,
            "unreadable": unreadable,
            "scope": "full" if scope == "full" else "condensed",
        })
    if error is None or project is None:
        response.headers["HX-Trigger"] = "projects-changed"
    return response


# The task editor. The card and the modal post these from their task lists,
# which target the whole card / modal (outerHTML): adding, renaming or removing
# a task renumbers the rows after it. `expect` is the task text the user saw,
# and `twins` how many of the section had it, so a list edited elsewhere
# meanwhile can't rename or remove a different task.


@router.post("/projects/{slug}/tasks/add")
def project_task_add(
    request: Request,
    slug: str,
    section: str = Form(...),
    text: str = Form(""),
    view: str = Form("modal"),
    scope: str = Form("full"),
):
    from app.services.projects import add_task

    try:
        add_task(slug, section, text)
        error = None
    except ValueError as e:
        error = str(e)
    return _render_project_tasks_view(request, slug, view, scope, error, focus_add=section, text=text)


@router.post("/projects/{slug}/tasks/rename")
def project_task_rename(
    request: Request,
    slug: str,
    section: str = Form(...),
    index: int = Form(...),
    text: str = Form(""),
    expect: str | None = Form(None),
    twins: int | None = Form(None),
    view: str = Form("modal"),
    scope: str = Form("full"),
):
    from app.services.projects import rename_task

    try:
        rename_task(slug, section, index, text, expected=expect, twins=twins)
        error = None
    except ValueError as e:
        error = str(e)
    # Focus stays with the task, on its ✎ (refused: in its rename field).
    return _render_project_tasks_view(request, slug, view, scope, error,
                                      focus_task=(section, index, "rename"), expect=expect, text=text)


@router.post("/projects/{slug}/tasks/remove")
def project_task_remove(
    request: Request,
    slug: str,
    section: str = Form(...),
    index: int = Form(...),
    expect: str | None = Form(None),
    twins: int | None = Form(None),
    view: str = Form("modal"),
    scope: str = Form("full"),
):
    from app.services.projects import remove_task

    try:
        remove_task(slug, section, index, expected=expect, twins=twins)
        error = None
    except ValueError as e:
        error = str(e)
    # Focus goes to the next task's checkbox, now in the removed one's place.
    # Refused: to this task's ✕, so Enter or Space tries the remove again
    # (on its checkbox, Space ticked the task).
    return _render_project_tasks_view(request, slug, view, scope, error,
                                      focus_task=(section, index, "done" if error is None else "remove"),
                                      expect=expect)


@router.post("/projects/{slug}/widgets/add")
def project_widget_add(
    request: Request,
    slug: str,
    wtype: str = Form(...),
    title: str = Form(""),
    text: str = Form(""),
    url: str = Form(""),
    assets: list[str] = Form([]),
    chart_range: int = Form(7),
    default_hashrate_ths: str = Form("1"),
):
    from app.routers.partials_projects import render_project_card, render_project_gone
    from app.services.projects import ProjectNotFound
    from app.services.widgets import add_widget

    config = {
        "text": text,
        "url": url,
        "assets": assets,
        "range": chart_range,
        "default_hashrate_ths": default_hashrate_ths,
    }
    try:
        add_widget(slug, wtype, title, config)
    except ProjectNotFound:
        # Deleted elsewhere while the modal was open: nothing to fix in the
        # form, so the card (and its modal) are taken out, and the page says so.
        return render_project_gone(request)
    except ValueError as e:
        return _form_error(request, str(e))
    # The card with the new widget; focus goes back to "＋ Add widget".
    return render_project_card(request, slug, expanded=True, focus_widget_add=True)


@router.post("/projects/{slug}/widgets/{widget_id}/delete")
def project_widget_delete(request: Request, slug: str, widget_id: str, after: str = Form(""),
                          nth: int = Form(0), expect: str | None = Form(None),
                          twins: int | None = Form(None)):
    from app.routers.partials_projects import render_project_card
    from app.services.projects import ProjectUnreadable, get_project_detail
    from app.services.widgets import delete_widget

    # Focus goes to the next widget's ✕ or, after the last one, to "＋ Add widget".
    # The ✕ is the `nth` of the widgets with its id (two can share one), named
    # by its title (`expect`): see delete_widget. A widget already removed
    # elsewhere (delete_widget counts it as removed, no error) is no longer
    # listed: its next one is the one its card showed after it (`after`), if
    # that is still there.
    try:
        project = get_project_detail(slug)
    except ProjectUnreadable:
        project = None  # delete_widget refuses it, and the card says why
    ids = [w["id"] for w in project["widgets"]] if project else []
    listed = [i for i, listed_id in enumerate(ids) if listed_id == widget_id]
    if 0 <= nth < len(listed):
        following = ids[listed[nth] + 1] if listed[nth] + 1 < len(ids) else None
    else:
        following = after if after in ids else None
    try:
        delete_widget(slug, widget_id, nth=nth, expected=expect, twins=twins)
    except ValueError as e:
        # Refused: focus goes to why, above the widgets as they are now.
        return render_project_card(request, slug, expanded=True, error=str(e), focus_error=True)
    return render_project_card(request, slug, expanded=True,
                               focus_widget=following, focus_widget_add=following is None)
