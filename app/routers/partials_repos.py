"""Repos-page partials: the /repos card grid, and each repo card collapsed or
expanded with its Overview and Bugs tabs (app/services/repos.py)."""
from fastapi import APIRouter, HTTPException, Request

from app.deps import templates
from app.services.repos import SCAN_TIMES, SCANS_PER_RUN, find_repo, list_repos, valid_name

router = APIRouter(prefix="/partials")

TABS = ("overview", "bugs")
REPO_GONE = ("That repo is no longer listed: it may have been deleted, renamed or archived away from "
             "this token on GitHub. Reload the page for the current list.")
# Offline the list is only what Hermes has scanned: a repo off it isn't gone.
REPO_UNREACHABLE = ("GitHub couldn't be asked about this repo just now. Reload the page to try again.")


def _repo_or_gone(request: Request, owner: str, name: str):
    """(repo, None), or (None, the response that takes the card's place)."""
    if not (valid_name(owner) and valid_name(name)):
        raise HTTPException(status_code=404)
    repo, offline = find_repo(owner, name)
    if repo is not None:
        return repo, None
    response = templates.TemplateResponse(request, "partials/repo_gone.html",
                                          {"message": REPO_UNREACHABLE if offline else REPO_GONE})
    # The card, or the error card in its place (main.py unhandled_error).
    response.headers["HX-Retarget"] = "closest .repo-card"
    response.headers["HX-Reswap"] = "outerHTML"
    return None, response


@router.get("/repos-page")
def repos_page_partial(request: Request):
    return templates.TemplateResponse(request, "partials/repos_page.html", {
        **list_repos(),
        "scan_times": SCAN_TIMES,
        "scans_per_run": SCANS_PER_RUN,
    })


@router.get("/repos/{owner}/{name}/card")
def repo_card(request: Request, owner: str, name: str, expanded: int = 0):
    repo, gone = _repo_or_gone(request, owner, name)
    if gone:
        return gone
    return templates.TemplateResponse(request, "partials/repo_card_inline.html", {
        "repo": repo,
        "expanded": bool(expanded),
        "tab": "overview",
        "scan_times": SCAN_TIMES,
        "scans_per_run": SCANS_PER_RUN,
    })


@router.get("/repos/{owner}/{name}/tab/{tab}")
def repo_tab(request: Request, owner: str, name: str, tab: str):
    if tab not in TABS:
        raise HTTPException(status_code=404)
    repo, gone = _repo_or_gone(request, owner, name)
    if gone:
        return gone
    return templates.TemplateResponse(request, "partials/repo_tabs.html", {
        "repo": repo,
        "tab": tab,
        "scan_times": SCAN_TIMES,
        "scans_per_run": SCANS_PER_RUN,
    })
