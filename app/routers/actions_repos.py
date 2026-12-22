"""The Repos page's one action: "Scan now" (app/services/repo_scan.py). It
answers with the button and its note as they are afterwards
(partials_repos.render_scan), as the other /actions routes answer with the
fragment that takes their button's place."""
from fastapi import APIRouter, Request

from app.routers import partials_repos
from app.routers.actions import run_cron_job
from app.services import repo_scan

router = APIRouter(prefix="/actions")


@router.post("/repos/scan")
def repos_scan_now(request: Request):
    """Start Hermes's repo-bug-scan cron job, unless a scan is running or no
    repo is new or changed. A sync route: it waits on GitHub and the Hermes
    CLI in a worker thread."""
    return partials_repos.render_scan(request, repo_scan.start_scan(run_cron_job))
